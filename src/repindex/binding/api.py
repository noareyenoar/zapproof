"""A separate application for identity binding.

**Why separate.** The score API is read-only: it opens SQLite in `mode=ro`, GB.4
proves it refuses every write verb, and the deployment mounts `data/` read-only. A
binding endpoint that issues challenges and records bindings is a writer, so it lives
in its own app with its own database (`data/bindings.db`). Importing this module from
`repindex.api.app` would couple the two; nothing does.

Run it with::

    uvicorn repindex.binding.api:app --port 8001

It is not part of the score API's deployment; see docs/binding.md for what was and was
not tested.
"""

from __future__ import annotations

import os
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Annotated, Any, Literal

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from starlette.datastructures import Headers
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from repindex.api.usage import client_ip
from repindex.binding.service import BindingService
from repindex.binding.store import BindingStore
from repindex.binding.verify import BindingError
from repindex.common.ratelimit import BucketLimiter

DEFAULT_DB_PATH = Path("data/bindings.db")

# N5: this app is unauthenticated and writable, so every entry point is bounded.
# 60 requests/minute per IP is generous for a two-signature flow and stops one host
# from filling the challenge table; 16 KiB is far above the largest legal body.
BINDING_RATE_LIMIT_PER_MINUTE = int(os.environ.get("BINDING_RATE_LIMIT_PER_MINUTE", "60"))
MAX_BODY_BYTES = 16 * 1024
MAX_EVENTS = 100
_binding_limiter = BucketLimiter(limit=BINDING_RATE_LIMIT_PER_MINUTE, max_keys=10_000)

app = FastAPI(
    title="Zapproof binding",
    version="0.1.0",
    description=(
        "Binds an EVM address to a Nostr public key with two signatures over a "
        "server-issued, single-use challenge. Separate from the read-only score API."
    ),
)

_service: BindingService | None = None


def get_service() -> BindingService:
    """One service per process, backed by `BINDING_DB` (default `data/bindings.db`)."""
    global _service
    if _service is None:
        path = Path(os.environ.get("BINDING_DB", str(DEFAULT_DB_PATH)))
        _service = BindingService(BindingStore(path))
    return _service


@app.exception_handler(BindingError)
async def binding_error(_: Request, exc: BindingError) -> JSONResponse:
    """Every refusal is a 400 with the reason code; none is a 500."""
    return JSONResponse(status_code=400, content={"error": str(exc)})


@app.exception_handler(RequestValidationError)
async def validation_error(_: Request, exc: RequestValidationError) -> JSONResponse:
    """A 422 that does not echo the submitted value back (R1-F3).

    FastAPI's default body carries `input` — the offending bytes the caller just sent —
    and `ctx`. On an unauthenticated writer that doubles the traffic and reflects the
    caller's content into clients and logs. The field location, message and error type
    are enough to fix a request.
    """
    details = [
        {
            "loc": [str(part) for part in error.get("loc", ())],
            "msg": str(error.get("msg", "")),
            "type": str(error.get("type", "")),
        }
        for error in exc.errors()
    ]
    return JSONResponse(
        status_code=422, content={"error": "invalid_request", "details": details}
    )


async def _send_too_large(scope: Scope, receive: Receive, send: Send) -> None:
    response = JSONResponse(status_code=413, content={"error": "request_too_large"})
    await response(scope, receive, send)


class BodySizeLimitMiddleware:
    """Bound the request body even when no `Content-Length` is declared (N5, R1-F3).

    The first version trusted the declared length alone, so `Transfer-Encoding:
    chunked` carried a body of any size into the app, which buffered it before any
    validation ran. Counting the chunks as they arrive stops the read at the cap; the
    413 is sent only if the app has not already started a response.
    """

    def __init__(self, app: ASGIApp, max_bytes: int = MAX_BODY_BYTES) -> None:
        self.app = app
        self.max_bytes = max_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        declared = Headers(scope=scope).get("content-length")
        if declared is not None:
            try:
                too_large = int(declared) > self.max_bytes
            except ValueError:
                too_large = True
            if too_large:
                await _send_too_large(scope, receive, send)
                return

        received = 0
        too_large = False
        sent_413 = False
        response_started = False

        async def limited_receive() -> Message:
            nonlocal received, too_large
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > self.max_bytes:
                    # Stop feeding the app. A disconnect is what an ASGI app already
                    # handles; raising a custom exception is not usable here because
                    # FastAPI turns any body-read exception into its own 400.
                    too_large = True
                    return {"type": "http.disconnect"}
            return message

        async def guarded_send(message: Message) -> None:
            nonlocal sent_413, response_started
            if too_large and not response_started:
                if not sent_413:
                    sent_413 = True
                    await _send_too_large(scope, receive, send)
                return
            if message["type"] == "http.response.start":
                response_started = True
            await send(message)

        try:
            await self.app(scope, limited_receive, guarded_send)
        except Exception:
            # The app failed because the body stopped early; the 413 below is the
            # answer. Any other failure still propagates.
            if not too_large:
                raise
        finally:
            if too_large and not sent_413 and not response_started:
                sent_413 = True
                await _send_too_large(scope, receive, send)


# Registered before the rate limiter so the limiter (added last, therefore outermost)
# sees every request, including one that would be refused for its size.
app.add_middleware(BodySizeLimitMiddleware)


@app.middleware("http")
async def rate_limit(
    request: Request, call_next: Callable[[Request], Awaitable[Response]]
) -> Response:
    """Per-IP limit, bounded and IPv6-aware, for every route (N5)."""
    if not _binding_limiter.allow(client_ip(request.scope)):
        return JSONResponse(status_code=429, content={"error": "rate_limit_exceeded"})
    return await call_next(request)


class ChallengeRequest(BaseModel):
    evm_address: str = Field(
        min_length=1, max_length=42, description="20-byte hex EVM address"
    )
    nostr_pubkey: str = Field(
        min_length=1, max_length=66, description="32-byte x-only hex pubkey"
    )


class ChallengeResponse(BaseModel):
    nonce: str
    evm_address: str
    nostr_pubkey: str
    issued_at: int
    expires_at: int
    message: str = Field(description="hex of the exact bytes both keys must sign")


class VerifyRequest(BaseModel):
    nonce: str = Field(min_length=1, max_length=66)
    evm_signature: str = Field(min_length=1, max_length=132)
    nostr_signature: str = Field(min_length=1, max_length=132)


class RevokeRequest(BaseModel):
    evm_address: str = Field(min_length=1, max_length=42)
    by: Literal["evm", "nostr"]
    signature: str = Field(min_length=1, max_length=132)


class RotateRequest(BaseModel):
    evm_address: str = Field(min_length=1, max_length=42)
    new_nostr_pubkey: str = Field(min_length=1, max_length=66)
    nostr_signature: str = Field(min_length=1, max_length=132)


def _public(binding: dict[str, Any]) -> dict[str, Any]:
    """What a caller may see. Signatures are proofs, not secrets, but they are omitted."""
    return {
        "evm_address": binding["evm_address"],
        "nostr_pubkey": binding["nostr_pubkey"],
        "created_at": binding["created_at"],
        "updated_at": binding["updated_at"],
        # The current sequence must be signed into the next rotation message; without
        # it a client cannot form a signature the server will accept (N4).
        "rotation_seq": binding["rotation_seq"],
        "revoked_at": binding["revoked_at"],
        "revoked_by": binding["revoked_by"],
        "active": binding["revoked_at"] is None,
    }


@app.post("/v1/bindings/challenge", response_model=ChallengeResponse)
def create_challenge(
    request: Request,
    body: ChallengeRequest,
    service: Annotated[BindingService, Depends(get_service)],
) -> ChallengeResponse:
    challenge = service.issue(
        evm_address=body.evm_address,
        nostr_pubkey=body.nostr_pubkey,
        client_ip=client_ip(request.scope),
    )
    return ChallengeResponse(
        nonce=challenge.nonce,
        evm_address=challenge.evm_address,
        nostr_pubkey=challenge.nostr_pubkey,
        issued_at=challenge.issued_at,
        expires_at=challenge.expires_at,
        message=challenge.message().hex(),
    )


@app.post("/v1/bindings", status_code=201)
def create_binding(
    body: VerifyRequest, service: Annotated[BindingService, Depends(get_service)]
) -> dict[str, Any]:
    binding = service.verify(
        nonce=body.nonce,
        evm_signature=body.evm_signature,
        nostr_signature=body.nostr_signature,
    )
    return _public(binding)


@app.post("/v1/bindings/revoke")
def revoke_binding(
    body: RevokeRequest, service: Annotated[BindingService, Depends(get_service)]
) -> dict[str, Any]:
    binding = service.revoke(evm_address=body.evm_address, by=body.by, signature=body.signature)
    return _public(binding)


@app.post("/v1/bindings/rotate")
def rotate_binding(
    body: RotateRequest, service: Annotated[BindingService, Depends(get_service)]
) -> dict[str, Any]:
    binding = service.rotate(
        evm_address=body.evm_address,
        new_nostr_pubkey=body.new_nostr_pubkey,
        nostr_signature=body.nostr_signature,
    )
    return _public(binding)


@app.get("/v1/bindings/{evm_address}")
def read_binding(
    evm_address: str, service: Annotated[BindingService, Depends(get_service)]
) -> dict[str, Any]:
    binding = service.lookup(evm_address)
    if binding is None:
        raise HTTPException(status_code=404, detail="no binding for this address")
    result = _public(binding)
    result["events"] = service.store.events(binding["evm_address"], limit=MAX_EVENTS)
    return result

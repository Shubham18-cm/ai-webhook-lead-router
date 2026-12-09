import sqlite3
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI, HTTPException, Request
from pydantic import ValidationError
from starlette.concurrency import run_in_threadpool

from .config import Settings
from .idempotency import Busy, Conflict, Ledger, NeedsReview
from .models import IncomingLeadWebhook, RoutingReceipt
from .openai_qualifier import ProviderError
from .security import SignatureError, verify
from .service import Router

MAX_BODY = 64 * 1024


def create_app(settings: Settings | None = None):
    @asynccontextmanager
    async def lifespan(app):
        config = settings or Settings()
        with httpx.Client(timeout=httpx.Timeout(15, connect=5), follow_redirects=False) as http:
            app.state.router = Router(config, Ledger(config.database_path), http)
            yield

    app = FastAPI(title="AI Webhook Lead Router", version="1.0.0", lifespan=lifespan)

    @app.get("/health")
    def health():
        return {"status": "ok"}

    @app.get("/stats")
    def stats(request: Request):
        try:
            counts = request.app.state.router.ledger.stats()
        except sqlite3.OperationalError as exc:
            raise HTTPException(503, "Ledger unavailable") from exc
        return {"unique_deliveries": sum(counts.values()), "by_state": counts}

    @app.post(
        "/webhooks/leads",
        response_model=RoutingReceipt,
        openapi_extra={
            "requestBody": {
                "required": True,
                "content": {
                    "application/json": {"schema": IncomingLeadWebhook.model_json_schema()}
                },
            }
        },
    )
    async def receive(request: Request):
        router = request.app.state.router
        body = bytearray()
        async for chunk in request.stream():
            if len(body) + len(chunk) > MAX_BODY:
                raise HTTPException(413, "Webhook exceeds 64 KiB")
            body.extend(chunk)
        raw = bytes(body)
        headers = ("X-Webhook-Signature", "X-Webhook-Timestamp", "X-Idempotency-Key")
        if any(len(request.headers.getlist(h)) > 1 for h in headers):
            raise HTTPException(401, "Ambiguous signing headers")
        signature, timestamp, key = (request.headers.get(h, "") for h in headers)
        try:
            verify(
                router.settings.webhook_secret.get_secret_value(),
                raw,
                signature,
                timestamp,
                key,
                router.settings.replay_window_seconds,
            )
        except SignatureError as exc:
            raise HTTPException(401, "Invalid webhook signature or timestamp") from exc
        if (
            request.headers.get("content-type", "").split(";")[0].strip().lower()
            != "application/json"
        ):
            raise HTTPException(415, "Expected application/json")
        try:
            lead = IncomingLeadWebhook.model_validate_json(raw)
        except ValidationError as exc:
            raise HTTPException(
                422,
                [
                    {"field": list(e["loc"]), "type": e["type"]}
                    for e in exc.errors(include_input=False, include_url=False)
                ],
            ) from exc
        try:
            return await run_in_threadpool(router.route, lead, key)
        except Conflict as exc:
            raise HTTPException(409, "Idempotency key already used for different input") from exc
        except NeedsReview as exc:
            raise HTTPException(409, "Delivery requires operator reconciliation") from exc
        except ProviderError as exc:
            raise HTTPException(
                503, str(exc), headers={"Retry-After": str(exc.retry_after)}
            ) from exc
        except (Busy, sqlite3.OperationalError) as exc:
            raise HTTPException(
                503, "Delivery pending; retry the same event", headers={"Retry-After": "5"}
            ) from exc

    return app


app = create_app()

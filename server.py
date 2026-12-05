"""Webhook server for the WhatsApp Cloud API.

    uvicorn server:create_app --factory --port 8000
    python server.py                                  same thing

Endpoints:
    GET  /webhook   Meta's verification handshake (hub.challenge)
    POST /webhook   incoming messages and delivery statuses
    GET  /health    counts, and whether sending is live or dry-run

Order of operations on a POST, and why:
    1. verify X-Hub-Signature-256 against the app secret. Without this anyone
       who finds the URL can post a fake "payment done" from any number.
    2. write each new message to SQLite (dedupe on message id).
    3. answer 200. Meta retries anything slower or non-200, so the reply has to
       come before the SIE calls, which take a few seconds for a voice note.
    4. process in the background.
A crash between 3 and 4 is recovered on the next start (LiveAgent.recover).

Configuration comes from .env; see .env.example.
"""
from __future__ import annotations

import contextlib
import hmac
import json
import os
import pathlib
import threading

from dotenv import load_dotenv
from starlette.applications import Starlette
from starlette.background import BackgroundTask
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse
from starlette.routing import Route

from agent.live import LiveAgent
from agent.store import Store
from agent.whatsapp import WhatsAppClient, parse_webhook, verify_signature

ROOT = pathlib.Path(__file__).resolve().parent
MAX_BODY = 2_000_000          # Meta batches up to 1000 updates; this is plenty


def _truthy(v) -> bool:
    return str(v).strip().lower() in ("1", "true", "yes", "on")


def create_app(agent: LiveAgent | None = None, verify_token: str | None = None,
               app_secret: str | None = None, allow_unsigned: bool | None = None,
               recover_on_start: bool = True) -> Starlette:
    load_dotenv(ROOT / ".env")
    verify_token = verify_token if verify_token is not None else os.getenv("WHATSAPP_VERIFY_TOKEN", "")
    app_secret = app_secret if app_secret is not None else os.getenv("WHATSAPP_APP_SECRET", "")
    if allow_unsigned is None:
        allow_unsigned = _truthy(os.getenv("WHATSAPP_ALLOW_UNSIGNED", "0"))

    if agent is None:
        store = Store(os.getenv("AGENT_DB", ROOT / "var" / "agent.db"))
        agent = LiveAgent(store, WhatsAppClient())

    async def verify(request: Request):
        q = request.query_params
        token = q.get("hub.verify_token", "")
        if (q.get("hub.mode") == "subscribe" and verify_token
                and hmac.compare_digest(token, verify_token)):
            return PlainTextResponse(q.get("hub.challenge", ""))
        return PlainTextResponse("verification failed", status_code=403)

    async def receive(request: Request):
        body = await request.body()
        if len(body) > MAX_BODY:
            return JSONResponse({"error": "payload too large"}, status_code=413)
        if not allow_unsigned:
            if not app_secret:
                return JSONResponse({"error": "WHATSAPP_APP_SECRET is not set"}, status_code=500)
            if not verify_signature(body, request.headers.get("x-hub-signature-256"), app_secret):
                agent.store.audit("bad_signature", ip=request.client.host if request.client else None)
                return JSONResponse({"error": "bad signature"}, status_code=401)
        try:
            payload = json.loads(body)
        except ValueError:
            return JSONResponse({"error": "not JSON"}, status_code=400)

        parsed = parse_webhook(payload)
        new = [m for m in parsed["messages"] if agent.store.claim_inbound(m)]
        for s in parsed["statuses"]:
            agent.on_status(s)
        dupes = len(parsed["messages"]) - len(new)
        if dupes:
            agent.store.audit("duplicate_webhook", count=dupes)

        task = BackgroundTask(agent.handle_many, new) if new else None
        return JSONResponse({"ok": True, "new": len(new), "duplicates": dupes,
                             "statuses": len(parsed["statuses"]),
                             "ignored": len(parsed["ignored"])}, background=task)

    async def health(request: Request):
        return JSONResponse({"ok": True, **agent.store.counts(),
                             "dry_run": agent.client.dry_run,
                             "whatsapp_configured": agent.client.configured,
                             "media_stub": agent.client.stub_dir is not None,
                             "signature_check": not allow_unsigned})

    @contextlib.asynccontextmanager
    async def lifespan(app):
        if recover_on_start:
            threading.Thread(target=agent.recover, daemon=True).start()
        yield
        agent.flush()

    app = Starlette(routes=[Route("/webhook", verify, methods=["GET"]),
                            Route("/webhook", receive, methods=["POST"]),
                            Route("/health", health, methods=["GET"])],
                    lifespan=lifespan)
    app.state.agent = agent
    return app


if __name__ == "__main__":
    import uvicorn
    uvicorn.run("server:create_app", factory=True, host=os.getenv("HOST", "127.0.0.1"),
                port=int(os.getenv("PORT", "8000")))

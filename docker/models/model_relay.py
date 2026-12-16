"""Route the two Gemma checkpoints by their actual serving IDs."""
from __future__ import annotations

import json
import os
from collections import Counter
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
from anyio import CancelScope
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse
from starlette.background import BackgroundTask

BACKENDS = {
    "a6000": os.getenv("MENO_A6000_URL", "http://127.0.0.1:9020").rstrip("/"),
    "h100": os.getenv("MENO_H100_URL", "http://127.0.0.1:9031").rstrip("/"),
}
PRIMARY_MODEL = "gemma-4-26B-A4B-it"
RESERVE_MODEL = "gemma-4-12B-it"
RETRYABLE_CODES = {500, 502, 503, 504}
MODEL_PATHS = {"/v1/chat/completions", "/v1/completions", "/tokenize"}
CONTROL = Path(os.environ.get("MENO_AUDIT_PROXY_CONTROL", "/etc/meno/proxy-control.json"))
ALLOWED = {"/v1/models", "/v1/chat/completions", "/v1/completions", "/tokenize", "/health", "/metrics"}
DROP = {"host", "authorization", "cookie", "connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
        "te", "trailer", "transfer-encoding", "upgrade", "content-length", "content-encoding", "set-cookie"}
COUNTS: Counter = Counter()
ACTIVE: Counter = Counter()


def selected_backend():
    value = json.loads(CONTROL.read_text())["backend"]
    if value not in BACKENDS:
        raise ValueError("Unrecognized maintenance backend")
    return value


def destinations(route, preferred, body, *, exact=False):
    if route not in MODEL_PATHS:
        if route in {"/v1/models", "/health"} and preferred == "h100":
            return [("h100", body), ("a6000", body)]
        return [(preferred, body)]
    try:
        payload = json.loads(body)
    except (ValueError, UnicodeError):
        return [(preferred, body)]
    if not isinstance(payload, dict):
        return [(preferred, body)]
    model = payload.get("model")
    if model == RESERVE_MODEL:
        return [("a6000", body)]
    if model == PRIMARY_MODEL:
        if exact:
            return [("h100", body)] if preferred == "h100" else []
        reserve = json.dumps({**payload, "model": RESERVE_MODEL}, ensure_ascii=False).encode()
        return [("h100", body), ("a6000", reserve)] if preferred == "h100" else [("a6000", reserve)]
    return [(preferred, body)]


@asynccontextmanager
async def lifespan(app):
    async with httpx.AsyncClient(trust_env=False, timeout=httpx.Timeout(600, connect=8),
                                limits=httpx.Limits(max_connections=1024, max_keepalive_connections=256)) as client:
        app.state.client = client
        yield


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)


@app.get("/__audit_status")
async def status():
    return {"backend": selected_backend(), "counts": dict(COUNTS), "active": dict(ACTIVE)}


@app.api_route("/{path:path}", methods=["GET", "POST"])
async def relay(request: Request, path: str):
    route = "/" + path
    if route not in ALLOWED:
        return JSONResponse({"error": "Unsupported model path"}, status_code=404)
    body = await request.body()
    if len(body) > 4 * 1024 * 1024:
        return JSONResponse({"error": "Request exceeds maintenance relay limit"}, status_code=413)
    client = request.app.state.client
    request_drop = DROP - {"content-encoding"}
    headers = {key: value for key, value in request.headers.items() if key.lower() not in request_drop}
    options = destinations(route, selected_backend(), body, exact=request.headers.get("X-Meno-Exact-Model") == "1")
    if not options:
        return JSONResponse({"error": "The requested model is unavailable"}, status_code=503)
    for index, (backend, attempt_body) in enumerate(options):
        final = index == len(options) - 1
        target = BACKENDS[backend] + route
        if request.url.query:
            target += "?" + request.url.query
        COUNTS[backend + ".requests"] += 1
        ACTIVE[backend] += 1
        try:
            upstream = await client.send(
                client.build_request(request.method, target, content=attempt_body, headers=headers), stream=True,
            )
        except httpx.HTTPError:
            ACTIVE[backend] -= 1
            COUNTS[backend + ".connect_errors"] += 1
            if not final:
                continue
            return JSONResponse({"error": "Model server unavailable"}, status_code=503,
                                headers={"X-Meno-Audit-Backend": backend})
        except BaseException:
            ACTIVE[backend] -= 1
            raise
        COUNTS[backend + ".status." + str(upstream.status_code)] += 1
        if final or upstream.status_code not in RETRYABLE_CODES:
            break
        try:
            with CancelScope(shield=True):
                await upstream.aclose()
        finally:
            ACTIVE[backend] -= 1
    closed = False

    async def close():
        nonlocal closed
        if not closed:
            closed = True
            try:
                with CancelScope(shield=True):
                    await upstream.aclose()
            finally:
                ACTIVE[backend] -= 1

    async def chunks():
        try:
            async for chunk in upstream.aiter_bytes():
                yield chunk
        finally:
            await close()

    output_headers = {key: value for key, value in upstream.headers.items() if key.lower() not in DROP}
    output_headers["X-Meno-Audit-Backend"] = backend
    return StreamingResponse(chunks(), status_code=upstream.status_code, headers=output_headers,
                             background=BackgroundTask(close))

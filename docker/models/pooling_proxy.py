"""Route BGE pooling to the H100, with local A6000 failover."""

from __future__ import annotations

import argparse
import asyncio
from collections import Counter
from contextlib import asynccontextmanager
from dataclasses import dataclass
import json
from types import MappingProxyType
from time import monotonic

import httpx
from fastapi import FastAPI, HTTPException, Request
from starlette.responses import Response


ROUTE_HEADER = 'X-Meno-Pooling-Backend'
MAX_BODY_BYTES = 16 * 1024 * 1024
MAX_POOL_CONNECTIONS = 128


@dataclass(frozen=True)
class PoolingRoute:
    h100_port: int
    a6000_port: int
    client_model: str
    h100_model: str
    operations: frozenset[str]


ROUTES = MappingProxyType({
    'embedding': PoolingRoute(18037, 8001, 'BAAI/bge-m3', 'bge-m3', frozenset({'v1/embeddings'})),
    'rerank': PoolingRoute(18038, 8002, 'BAAI/bge-reranker-v2-m3', 'bge-reranker-v2-m3',
                           frozenset({'v1/score', 'v1/rerank'})),
})


class Failover:
    """Skip a failing H100 route until one probe confirms recovery."""

    def __init__(self, cooldown):
        self.cooldown = cooldown
        self.retry_at = 0.0
        self.probing = False

    def claim(self):
        if not self.retry_at:
            return False
        if self.probing or monotonic() < self.retry_at:
            return None
        self.probing = True
        return True

    def finish(self, probe, failed):
        if failed:
            self.retry_at = monotonic() + self.cooldown
        elif failed is False and probe:
            self.retry_at = 0.0
        if probe:
            self.probing = False


async def read_request(request, route):
    if request.method != 'POST':
        return b'', b''
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > MAX_BODY_BYTES:
            raise HTTPException(413, 'Pooling request is too large')
        body.extend(chunk)
    original = bytes(body)
    try:
        payload = json.loads(original)
    except (ValueError, RecursionError) as error:
        raise HTTPException(400, 'Invalid pooling JSON') from error
    if not isinstance(payload, dict):
        raise HTTPException(400, 'A pooling request must be a JSON object')
    if 'model' not in payload:
        return original, original
    if payload['model'] != route.client_model:
        raise HTTPException(400, 'Unsupported pooling model')
    payload['model'] = route.h100_model
    return original, json.dumps(payload, ensure_ascii=True, separators=(',', ':')).encode()


async def upstream(client, port, suffix, method, headers, body, timeout):
    try:
        async with asyncio.timeout(timeout):
            async with client.stream(method, f'http://127.0.0.1:{port}/{suffix}',
                                     headers=headers, content=body) as reply:
                output = bytearray()
                async for chunk in reply.aiter_bytes():
                    if len(output) + len(chunk) > MAX_BODY_BYTES:
                        return None
                    output.extend(chunk)
                return reply.status_code, reply.headers.get('content-type', 'application/json'), bytes(output)
    except (TimeoutError, httpx.RequestError):
        return None


def render(result, backend, suffix, route):
    status, content_type, output = result
    if backend == 'h100' and 200 <= status < 300:
        # Present the stable ID in the models list and in OpenAI inference results.
        try:
            document = json.loads(output)
        except (ValueError, RecursionError):
            document = None
        if isinstance(document, dict):
            if document.get('model') == route.h100_model:
                document['model'] = route.client_model
                output = json.dumps(document, ensure_ascii=True, separators=(',', ':')).encode()
            elif suffix == 'v1/models':
                for model in document.get('data') or []:
                    if isinstance(model, dict) and model.get('id') == route.h100_model:
                        model['id'] = route.client_model
                output = json.dumps(document, ensure_ascii=True, separators=(',', ':')).encode()
    return Response(output, status_code=status, headers={'Content-Type': content_type, ROUTE_HEADER: backend})


def make_app(*, embedding_timeout=2.0, rerank_timeout=5.0, fallback_timeout=12.0, cooldown=5.0,
             a6000_rerank_port=None, transport=None):
    primary_timeouts = {'embedding': embedding_timeout, 'rerank': rerank_timeout}

    @asynccontextmanager
    async def lifespan(app):
        app.state.failover = {lane: Failover(cooldown) for lane in ROUTES}
        app.state.tuned_failover = Failover(cooldown)
        app.state.completed = {lane: Counter(h100=0, a6000=0) for lane in ROUTES}
        limits = httpx.Limits(max_connections=MAX_POOL_CONNECTIONS, max_keepalive_connections=32)
        settings = dict(timeout=httpx.Timeout(None, connect=0.5, pool=0.5), limits=limits,
                        follow_redirects=False, trust_env=False, transport=transport)
        async with httpx.AsyncClient(**settings) as primary, httpx.AsyncClient(**settings) as fallback:
            app.state.clients = (primary, fallback)
            yield

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)

    @app.get('/health')
    async def health(request: Request):
        return {'status': 'ok', 'completed': request.app.state.completed}

    @app.api_route('/{lane}/{suffix:path}', methods=['GET', 'POST'])
    async def route_pooling(lane: str, suffix: str, request: Request):
        route = ROUTES.get(lane)
        if not route or (request.method == 'GET' and suffix != 'v1/models') or (
            request.method == 'POST' and suffix not in route.operations
        ):
            raise HTTPException(404, 'Unknown pooling path')

        request_headers = {name: request.headers[name] for name in ('content-type', 'authorization')
                           if name in request.headers}
        original, translated = await read_request(request, route)
        primary, fallback = request.app.state.clients
        circuit = request.app.state.failover[lane]
        probe = circuit.claim()
        if probe is not None:
            failed = None
            try:
                result = await upstream(primary, route.h100_port, suffix, request.method,
                                        request_headers, translated, primary_timeouts[lane])
                failed = result is None or result[0] >= 500
                if not failed:
                    if request.method == 'POST' and result[0] < 300:
                        request.app.state.completed[lane]['h100'] += 1
                    return render(result, 'h100', suffix, route)
            finally:
                circuit.finish(probe, failed)

        result = None
        fallback_deadline = monotonic() + fallback_timeout
        tuned = request.app.state.tuned_failover
        tuned_probe = tuned.claim() if lane == 'rerank' and a6000_rerank_port else None
        profile = 'baseline'
        if tuned_probe is not None:
            tuned_failed = None
            try:
                result = await upstream(fallback, a6000_rerank_port, suffix, request.method,
                                        request_headers, original, fallback_timeout / 2)
                tuned_failed = result is None or result[0] >= 500
                if tuned_failed:
                    result = None
                else:
                    profile = '32/8192'
            finally:
                tuned.finish(tuned_probe, tuned_failed)
        if result is None:
            result = await upstream(fallback, route.a6000_port, suffix, request.method,
                                    request_headers, original, max(0, fallback_deadline - monotonic()))
        if result is None:
            raise HTTPException(503, 'No pooling backend is available')
        if request.method == 'POST' and 200 <= result[0] < 300:
            request.app.state.completed[lane]['a6000'] += 1
        reply = render(result, 'a6000', suffix, route)
        reply.headers['X-Meno-Pooling-Profile'] = profile
        return reply

    return app


def main():
    import uvicorn

    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument('--embedding-timeout', type=float, default=2.0)
    cli.add_argument('--rerank-timeout', type=float, default=5.0)
    cli.add_argument('--fallback-timeout', type=float, default=12.0)
    cli.add_argument('--cooldown', type=float, default=5.0)
    cli.add_argument('--a6000-rerank-port', type=int, choices=(19482,))
    args = cli.parse_args()
    if min(args.embedding_timeout, args.rerank_timeout, args.fallback_timeout, args.cooldown) <= 0:
        cli.error('timeouts and cooldown must be positive')
    uvicorn.run(make_app(**vars(args)), host='127.0.0.1', port=18001, access_log=False,
                limit_concurrency=256, timeout_keep_alive=5)


if __name__ == '__main__':
    main()

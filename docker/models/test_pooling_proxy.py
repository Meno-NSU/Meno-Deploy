import asyncio
import json
import unittest

import httpx

from pooling_proxy import ROUTE_HEADER, make_app


class PoolingProxyTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.failure = {}
        self.calls = []
        self.app = make_app(embedding_timeout=0.02, rerank_timeout=0.02, fallback_timeout=0.1,
                            cooldown=0.05, transport=httpx.MockTransport(self.upstream))
        self.stack = self.app.router.lifespan_context(self.app)
        await self.stack.__aenter__()
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app), base_url='http://proxy.test')

    async def asyncTearDown(self):
        await self.client.aclose()
        await self.stack.__aexit__(None, None, None)

    async def upstream(self, request):
        port = request.url.port
        self.calls.append((port, request.url.path, request.content, request.headers.get('authorization')))
        action = self.failure.get(port)
        if action == 'connection':
            raise httpx.ConnectError('mock connection error', request=request)
        if action == 'timeout':
            await asyncio.sleep(0.1)
        if isinstance(action, int):
            return httpx.Response(action, json={'error': 'mock status'})
        if request.url.path == '/v1/models':
            return httpx.Response(200, json={'data': [{'id': 'bge-m3'}]})
        return httpx.Response(200, json={'model': json.loads(request.content)['model'], 'data': []})

    async def test_h100_alias_route_header_and_auth(self):
        response = await self.client.post('/embedding/v1/embeddings',
                                          json={'model': 'BAAI/bge-m3', 'input': ['пример']},
                                          headers={'Authorization': 'Bearer fixture'})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers[ROUTE_HEADER], 'h100')
        self.assertEqual(response.json()['model'], 'BAAI/bge-m3')
        port, path, payload, auth = self.calls.pop()
        self.assertEqual((port, path, auth), (18037, '/v1/embeddings', 'Bearer fixture'))
        self.assertEqual(json.loads(payload), {'model': 'bge-m3', 'input': ['пример']})
        models = await self.client.get('/embedding/v1/models')
        self.assertEqual(models.json()['data'][0]['id'], 'BAAI/bge-m3')

    async def test_5xx_replays_exact_bytes_only_to_fallback_and_recovers(self):
        raw = b' {"text_2": ["document"], "model": "BAAI/bge-reranker-v2-m3", "text_1":"question"} '
        self.failure[18038] = 503
        response = await self.client.post('/rerank/v1/score', content=raw)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers[ROUTE_HEADER], 'a6000')
        self.assertEqual([call[0] for call in self.calls], [18038, 8002])
        self.assertEqual(json.loads(self.calls[0][2])['model'], 'bge-reranker-v2-m3')
        self.assertEqual(self.calls[1][2], raw)
        self.failure.clear()
        await self.client.post('/rerank/v1/score', content=raw)
        result = await self.client.post('/embedding/v1/embeddings', json={'model': 'BAAI/bge-m3', 'input': ['x']})
        self.assertEqual(result.headers[ROUTE_HEADER], 'h100')
        self.assertEqual([call[0] for call in self.calls], [18038, 8002, 8002, 18037])
        await asyncio.sleep(0.055)
        result = await self.client.post('/rerank/v1/rerank', content=raw)
        self.assertEqual(result.headers[ROUTE_HEADER], 'h100')
        self.assertEqual(self.calls[-1][0], 18038)

    async def test_connection_and_timeout_fail_over(self):
        self.failure.update({18037: 'connection', 18038: 'timeout'})
        embedding, score = await asyncio.gather(
            self.client.post('/embedding/v1/embeddings', json={'model': 'BAAI/bge-m3', 'input': ['x']}),
            self.client.post('/rerank/v1/score', json={'model': 'BAAI/bge-reranker-v2-m3', 'text_1': 'x', 'text_2': ['y']}),
        )
        self.assertEqual([response.headers[ROUTE_HEADER] for response in (embedding, score)], ['a6000', 'a6000'])
        self.assertEqual(sorted(call[0] for call in self.calls), [8001, 8002, 18037, 18038])

    async def post_score_with_tuned_fallback(self, raw):
        app = make_app(a6000_rerank_port=19482, transport=httpx.MockTransport(self.upstream))
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://proxy.test') as client:
                return await client.post('/rerank/v1/score', content=raw, headers={'Authorization': 'Bearer fixture'})

    async def test_unavailable_h100_prefers_tuned_a6000(self):
        raw = b' {"text_2": ["document"], "model": "BAAI/bge-reranker-v2-m3", "text_1": "question"} '
        self.failure[18038] = 503
        response = await self.post_score_with_tuned_fallback(raw)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers[ROUTE_HEADER], 'a6000')
        self.assertEqual(response.headers['X-Meno-Pooling-Profile'], '32/8192')
        self.assertEqual(response.json()['model'], 'BAAI/bge-reranker-v2-m3')
        self.assertEqual([call[0] for call in self.calls], [18038, 19482])
        self.assertEqual(json.loads(self.calls[0][2])['model'], 'bge-reranker-v2-m3')
        self.assertEqual(self.calls[1], (19482, '/v1/score', raw, 'Bearer fixture'))

    async def test_unavailable_tuned_a6000_preserves_legacy_fallback(self):
        raw = b' {"text_2": ["document"], "model": "BAAI/bge-reranker-v2-m3", "text_1": "question"} '
        self.failure.update({18038: 'connection', 19482: 503})
        response = await self.post_score_with_tuned_fallback(raw)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers[ROUTE_HEADER], 'a6000')
        self.assertEqual(response.headers['X-Meno-Pooling-Profile'], 'baseline')
        self.assertEqual(response.json()['model'], 'BAAI/bge-reranker-v2-m3')
        self.assertEqual([call[0] for call in self.calls], [18038, 19482, 8002])
        self.assertEqual(self.calls[1:], [
            (19482, '/v1/score', raw, 'Bearer fixture'),
            (8002, '/v1/score', raw, 'Bearer fixture'),
        ])

    async def test_invalid_inputs_and_unrelated_routes_do_not_fan_out(self):
        self.failure[18038] = 422
        response = await self.client.post('/rerank/v1/score', json={'model': 'BAAI/bge-reranker-v2-m3'})
        self.assertEqual(response.status_code, 422)
        self.assertEqual([call[0] for call in self.calls], [18038])
        self.assertEqual((await self.client.post('/rerank/v1/chat/completions', json={})).status_code, 404)
        self.assertEqual((await self.client.post('/embedding/v1/embeddings', content=b'[')).status_code, 400)
        self.assertEqual((await self.client.post('/embedding/v1/embeddings', json={'model': 'other'})).status_code, 400)
        self.assertEqual(len(self.calls), 1)

    async def test_both_connections_down(self):
        self.failure.update({18037: 'connection', 8001: 'connection'})
        response = await self.client.post('/embedding/v1/embeddings', json={'model': 'BAAI/bge-m3', 'input': ['x']})
        self.assertEqual(response.status_code, 503)
        self.assertNotIn(ROUTE_HEADER, response.headers)


if __name__ == '__main__':
    unittest.main()

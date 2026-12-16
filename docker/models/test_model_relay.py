import json

import httpx
import pytest
from fastapi.testclient import TestClient

import model_relay as relay


@pytest.mark.parametrize(
    ("model", "primary_status", "exact", "expected"),
    [
        (relay.PRIMARY_MODEL, 200, False, [("h100", relay.PRIMARY_MODEL)]),
        (relay.RESERVE_MODEL, 200, False, [("a6000", relay.RESERVE_MODEL)]),
        (relay.PRIMARY_MODEL, 503, False, [("h100", relay.PRIMARY_MODEL), ("a6000", relay.RESERVE_MODEL)]),
        (relay.PRIMARY_MODEL, 503, True, [("h100", relay.PRIMARY_MODEL)]),
    ],
)
def test_model_route(monkeypatch, model, primary_status, exact, expected):
    seen = []

    def upstream(request):
        choice = json.loads(request.content)["model"]
        route = "h100" if request.url.port == 9031 else "a6000"
        seen.append((route, choice))
        return httpx.Response(primary_status if route == "h100" else 200, json={"model": choice})

    monkeypatch.setattr(relay, "selected_backend", lambda: "h100")
    with TestClient(relay.app) as client:
        original = relay.app.state.client
        fake = httpx.AsyncClient(transport=httpx.MockTransport(upstream))
        relay.app.state.client = fake
        try:
            result = client.post("/v1/chat/completions", json={"model": model, "messages": []},
                                 headers={"X-Meno-Exact-Model": "1"} if exact else {})
        finally:
            relay.app.state.client = original
            client.portal.call(fake.aclose)
    assert seen == expected
    assert result.headers["x-meno-audit-backend"] == expected[-1][0]
    assert result.json()["model"] == expected[-1][1]


def test_exact_primary_is_unavailable_in_maintenance(monkeypatch):
    monkeypatch.setattr(relay, "selected_backend", lambda: "a6000")
    with TestClient(relay.app) as client:
        response = client.post("/v1/chat/completions", json={"model": relay.PRIMARY_MODEL},
                               headers={"X-Meno-Exact-Model": "1"})
    assert response.status_code == 503

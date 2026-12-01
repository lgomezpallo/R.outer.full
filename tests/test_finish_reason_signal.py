"""A cut answer must be reported as such, not as a normal "stop".

Callers (IAchat) can only continue an answer the Router tells it was cut.
These tests are fully offline.
"""
from dataclasses import replace

from fastapi.testclient import TestClient

import router.api as module
from router.catalog import BUILTINS, ModelSpec
from router.client import (
    ProviderClient,
    finish_reason_from,
    is_truncated,
    max_output_tokens,
)
from router.registry import RegisteredProvider
from router.router import Router
from router.state import RuntimeState
from router.types import RouteRequest


class FakeClient:
    def __init__(self, text, raw):
        self.text = text
        self.raw = raw
        self.requests = []

    def complete(self, provider, model, req):
        self.requests.append((provider.spec.id, model, req.task))
        return self.text, self.raw


def _router(raw, text="Unas 9 h de viaje."):
    router = Router(client=FakeClient(text, raw))
    router.add_provider("Groq", "secret", discover=False)
    return router


def test_cut_answer_carries_finish_reason():
    result = _router({"choices": [{"finish_reason": "length"}]}).process(
        RouteRequest(task="¿Cuánto tarda el viaje?")
    )
    assert result.ok is True
    assert result.finish_reason == "length"
    assert result.attempts[0].finish_reason == "length"


def test_normal_stop_is_not_reported_as_cut():
    result = _router({"choices": [{"finish_reason": "stop"}]}).process(
        RouteRequest(task="¿Cuánto tarda el viaje?")
    )
    assert result.finish_reason == "stop"
    assert is_truncated(result.finish_reason) is False


def test_route_endpoint_exposes_the_signal(monkeypatch):
    monkeypatch.setenv("ROUTER_SERVICE_TOKEN", "test-token")
    module.router = _router({"choices": [{"finish_reason": "length"}]})
    client = TestClient(module.app)
    body = client.post(
        "/route",
        headers={"Authorization": "Bearer test-token"},
        json={"task": "¿Cuánto tarda el viaje?"},
    ).json()
    assert body["truncated"] is True
    assert body["finish_reason"] == "length"


def test_openai_compatible_endpoint_stops_claiming_stop(monkeypatch):
    monkeypatch.setenv("ROUTER_SERVICE_TOKEN", "test-token")
    module.router = _router({"choices": [{"finish_reason": "length"}]})
    client = TestClient(module.app)
    body = client.post(
        "/v1/chat/completions",
        headers={"Authorization": "Bearer test-token"},
        json={"messages": [{"role": "user", "content": "¿Cuánto tarda el viaje?"}]},
    ).json()
    assert body["choices"][0]["finish_reason"] == "length"


def test_every_protocol_is_normalized():
    assert finish_reason_from({"choices": [{"finish_reason": "length"}]}) == "length"
    assert finish_reason_from({"stop_reason": "max_tokens"}) == "length"
    assert finish_reason_from({"stop_reason": "end_turn"}) == "end_turn"
    assert finish_reason_from({"candidates": [{"finishReason": "MAX_TOKENS"}]}) == "length"
    assert finish_reason_from({"candidates": [{"finishReason": "STOP"}]}) == "stop"
    # Unknown must stay unknown: guessing "stop" is what hid the cuts.
    assert finish_reason_from({}) is None
    assert finish_reason_from(None) is None
    assert is_truncated(None) is False


def test_output_budget_is_explicit_and_bounded(monkeypatch):
    monkeypatch.delenv("ROUTER_MAX_OUTPUT_TOKENS", raising=False)
    assert max_output_tokens() == 2048
    monkeypatch.setenv("ROUTER_MAX_OUTPUT_TOKENS", "1024")
    assert max_output_tokens() == 1024
    monkeypatch.setenv("ROUTER_MAX_OUTPUT_TOKENS", "garbage")
    assert max_output_tokens() == 2048
    monkeypatch.setenv("ROUTER_MAX_OUTPUT_TOKENS", "999999")
    assert max_output_tokens() == 2048
    # Explicit opt-out: send no budget at all.
    monkeypatch.setenv("ROUTER_MAX_OUTPUT_TOKENS", "0")
    assert max_output_tokens() == 0


def test_endpoint_that_rejects_the_budget_still_answers(monkeypatch):
    import httpx

    spec = next(item for item in BUILTINS if item.id == "groq")
    model = ModelSpec(
        "openai/gpt-oss-20b", frozenset({"chat"}), "unknown", billing_status="free"
    )
    provider = RegisteredProvider(replace(spec, models=(model,)), "fake-key", RuntimeState())
    payloads = []

    class FakeResponse:
        def __init__(self, status):
            self.status_code = status

        def raise_for_status(self):
            if self.status_code >= 400:
                request = httpx.Request("POST", "https://api.groq.com/openai/v1/chat/completions")
                raise httpx.HTTPStatusError(
                    "bad request", request=request,
                    response=httpx.Response(self.status_code, request=request),
                )

        def json(self):
            return {"choices": [{"message": {"content": "hola"}, "finish_reason": "stop"}]}

    class FakeHttp:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def post(self, url, headers=None, json=None):
            payloads.append(dict(json))
            return FakeResponse(400 if "max_tokens" in json else 200)

    monkeypatch.setattr("router.client.httpx.Client", FakeHttp)
    monkeypatch.delenv("ROUTER_MAX_OUTPUT_TOKENS", raising=False)
    text, _ = ProviderClient().complete(provider, "openai/gpt-oss-20b", RouteRequest(task="hola"))
    assert text == "hola"
    assert "max_tokens" in payloads[0]
    assert "max_tokens" not in payloads[1]


def test_openai_payload_sends_max_tokens(monkeypatch):
    spec = next(item for item in BUILTINS if item.id == "groq")
    model = ModelSpec(
        "openai/gpt-oss-20b", frozenset({"chat"}), "unknown", billing_status="free"
    )
    provider = RegisteredProvider(replace(spec, models=(model,)), "fake-key", RuntimeState())
    captured = {}

    class FakeResponse:
        status_code = 200

        def raise_for_status(self):
            return None

        def json(self):
            return {"choices": [{"message": {"content": "hola"}, "finish_reason": "stop"}]}

    class FakeHttp:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def post(self, url, headers=None, json=None):
            captured["payload"] = json
            return FakeResponse()

    monkeypatch.setattr("router.client.httpx.Client", FakeHttp)
    monkeypatch.delenv("ROUTER_MAX_OUTPUT_TOKENS", raising=False)
    text, raw = ProviderClient().complete(
        provider, "openai/gpt-oss-20b", RouteRequest(task="hola")
    )
    assert text == "hola"
    assert captured["payload"]["max_tokens"] == 2048
    assert finish_reason_from(raw) == "stop"

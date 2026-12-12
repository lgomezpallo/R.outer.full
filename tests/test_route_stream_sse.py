"""POST /route can stream the answer as SSE without breaking the JSON path.

IAchat asks for pieces only when the body carries stream=true AND the request
says Accept: text/event-stream. Everything else must answer exactly as before.
These tests are fully offline.
"""
import json

from fastapi.testclient import TestClient

import router.api as module
from router.router import Router


class FakeStreamClient:
    """Stands in for a provider that can stream tokens."""

    def __init__(self, chunks, finish_reason="stop", fail_after=None):
        self.chunks = chunks
        self.finish_reason = finish_reason
        self.fail_after = fail_after
        self.calls = []

    def stream(self, provider, model, req):
        self.calls.append((provider.spec.id, model))
        for index, chunk in enumerate(self.chunks):
            if self.fail_after == index:
                raise RuntimeError("provider_gone")
            yield ("delta", chunk)
        yield ("finish", self.finish_reason)

    def complete(self, provider, model, req):
        """Same provider, whole answer: what the JSON path must still get."""
        self.calls.append((provider.spec.id, model))
        return "".join(self.chunks), {"choices": [{"finish_reason": self.finish_reason}]}


class FakePlainClient:
    """Stands in for a provider that only answers whole."""

    def __init__(self, text="Hola, ¿qué tal?"):
        self.text = text
        self.calls = 0

    def complete(self, provider, model, req):
        self.calls += 1
        return self.text, {"choices": [{"finish_reason": "stop"}]}


def _router(client):
    router = Router(client=client)
    router.add_provider("Groq", "secret", discover=False)
    return router


def _events(body: str) -> list[dict]:
    result = []
    for block in body.split("\n\n"):
        block = block.strip()
        if not block.startswith("data: "):
            continue
        payload = block[len("data: "):].strip()
        if payload == "[DONE]":
            result.append({"done_marker": True})
            continue
        result.append(json.loads(payload))
    return result


def _post(client, body):
    return client.post(
        "/route",
        headers={
            "Authorization": "Bearer test-token",
            "Accept": "text/event-stream",
        },
        json=body,
    )


def test_stream_delivers_deltas_and_one_done_event(monkeypatch):
    monkeypatch.setenv("ROUTER_SERVICE_TOKEN", "test-token")
    module.router = _router(FakeStreamClient(["Hola, ", "¿qué tal?"]))
    client = TestClient(module.app)

    response = _post(client, {"task": "saludo", "stream": True})

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["x-accel-buffering"] == "no"
    events = [e for e in _events(response.text) if "done_marker" not in e]
    assert "".join(e.get("delta", "") for e in events) == "Hola, ¿qué tal?"
    done = [e for e in events if e.get("done") is True]
    assert len(done) == 1
    assert done[0]["finish_reason"] == "stop"


def test_cut_answer_reports_length(monkeypatch):
    monkeypatch.setenv("ROUTER_SERVICE_TOKEN", "test-token")
    module.router = _router(FakeStreamClient(["Uno, dos, "], finish_reason="length"))
    client = TestClient(module.app)

    events = _events(_post(client, {"task": "contá hasta cinco", "stream": True}).text)

    done = [e for e in events if e.get("done") is True]
    assert len(done) == 1
    assert done[0]["finish_reason"] == "length"


def test_without_stream_flag_the_answer_is_the_usual_json(monkeypatch):
    monkeypatch.setenv("ROUTER_SERVICE_TOKEN", "test-token")
    module.router = _router(FakePlainClient())
    client = TestClient(module.app)

    response = client.post(
        "/route",
        headers={
            "Authorization": "Bearer test-token",
            "Accept": "text/event-stream",
        },
        json={"task": "saludo"},
    )

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/json")
    assert response.json()["ok"] is True
    assert response.json()["text"] == "Hola, ¿qué tal?"


def test_without_sse_accept_the_answer_is_the_usual_json(monkeypatch):
    monkeypatch.setenv("ROUTER_SERVICE_TOKEN", "test-token")
    module.router = _router(FakeStreamClient(["Hola, ", "¿qué tal?"]))
    client = TestClient(module.app)

    response = client.post(
        "/route",
        headers={"Authorization": "Bearer test-token"},
        json={"task": "saludo", "stream": True},
    )

    assert response.headers["content-type"].startswith("application/json")
    assert response.json()["ok"] is True
    assert response.json()["text"] == "Hola, ¿qué tal?"


def test_provider_without_stream_support_falls_back_to_json(monkeypatch):
    monkeypatch.setenv("ROUTER_SERVICE_TOKEN", "test-token")
    module.router = _router(FakePlainClient("Respuesta entera."))
    client = TestClient(module.app)

    response = _post(client, {"task": "saludo", "stream": True})

    assert response.headers["content-type"].startswith("application/json")
    assert response.json()["text"] == "Respuesta entera."


def test_failure_mid_stream_ends_with_ok_false(monkeypatch):
    monkeypatch.setenv("ROUTER_SERVICE_TOKEN", "test-token")
    module.router = _router(FakeStreamClient(["Hola, ", "mundo"], fail_after=1))
    client = TestClient(module.app)

    events = _events(_post(client, {"task": "saludo", "stream": True}).text)

    assert events[0] == {"delta": "Hola, "}
    assert events[-1] == {"ok": False}
    assert not any(event.get("done") is True for event in events)


def test_stream_still_requires_authentication(monkeypatch):
    monkeypatch.setenv("ROUTER_SERVICE_TOKEN", "test-token")
    module.router = _router(FakeStreamClient(["Hola, "]))
    client = TestClient(module.app)

    response = client.post(
        "/route",
        headers={"Accept": "text/event-stream"},
        json={"task": "saludo", "stream": True},
    )

    assert response.status_code == 401
    assert not response.headers["content-type"].startswith("text/event-stream")

"""Offline fallback and request-trace regressions.

Only a scripted in-memory client is used. Test-only billing monkeypatching is
not account verification and never enables inference in deployed Router.
"""
import httpx
import pytest

from router import Router, RouteRequest
from router.catalog import CapabilityEvidence, ModelSpec, ProviderCatalog, ProviderSpec
from router.storage import RouterStore

pytestmark = pytest.mark.strict_billing


@pytest.fixture
def hypothetical_account_approval(monkeypatch):
    monkeypatch.setattr(
        "router.billing.account_billing_ineligibility_reason", lambda _: None
    )


def _model(name, *, priority=50, cost=5):
    return ModelSpec(
        id=name,
        capabilities=frozenset({"chat"}),
        model_class="standard",
        priority=priority,
        strategic_cost=cost,
        billing_status="free",
        evidence=(CapabilityEvidence("chat", "verified", "synthetic_offline", "2026-10-28"),),
    )


def _provider(name, *models, priority=50):
    endpoints = {
        "groq": "https://api.groq.com/openai/v1",
        "openrouter": "https://openrouter.ai/api/v1",
        "cloudflare": "https://api.cloudflare.com/client/v4/accounts/test-account/ai",
    }
    return ProviderSpec(
        id=name,
        aliases=(name,),
        base_url=endpoints[name],
        models=tuple(models),
        priority=priority,
        strategic_cost=10,
        discover_models=False,
    )


class ScriptedClient:
    def __init__(self, outcomes):
        self.outcomes = {key: list(values) for key, values in outcomes.items()}
        self.calls = []

    def complete(self, provider, model, request):
        key = (provider.spec.id, model)
        self.calls.append(key)
        outcome = self.outcomes[key].pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome, {"offline": True}


def _router(tmp_path, client, *providers, max_retries=0):
    store = RouterStore(tmp_path / "offline-fallback.db")
    router = Router(
        client=client,
        catalog=ProviderCatalog(tuple(providers)),
        store=store,
        max_retries=max_retries,
    )
    for provider in providers:
        router.add_provider(provider.id, "OFFLINE_FAKE_KEY", discover=False)
    return router, store


def _http_error(status, *, retry_after=None):
    request = httpx.Request("POST", "https://api.groq.com/openai/v1/chat/completions")
    headers = {"Retry-After": retry_after} if retry_after is not None else {}
    response = httpx.Response(status, request=request, headers=headers)
    return httpx.HTTPStatusError("synthetic status", request=request, response=response)


def test_same_provider_model_fallback_is_visible_in_trace(tmp_path, hypothetical_account_approval):
    client = ScriptedClient({
        ("groq", "primary"): [RuntimeError("synthetic model error")],
        ("groq", "secondary"): ["recovered"],
    })
    router, store = _router(
        tmp_path, client,
        _provider("groq", _model("primary", priority=90), _model("secondary", priority=20)),
    )
    response = router.route(RouteRequest("hola", decompose=False, application_name="offline"))
    assert response.ok and response.model == "secondary"
    assert client.calls == [("groq", "primary"), ("groq", "secondary")]
    trace = store.recent_request_traces(application_name="offline")[0]
    assert trace["fallback"] is True
    assert trace["model_fallback"] is True
    assert trace["provider_fallback"] is False
    assert [(a["model"], a["success"]) for a in trace["attempts"]] == [
        ("primary", False), ("secondary", True)
    ]


def test_retry_of_same_model_is_not_counted_as_fallback(tmp_path, hypothetical_account_approval):
    client = ScriptedClient({
        ("groq", "only"): [httpx.ReadTimeout("synthetic timeout"), "recovered"],
    })
    router, store = _router(
        tmp_path, client, _provider("groq", _model("only")), max_retries=1,
    )
    response = router.route(RouteRequest("hola", decompose=False))
    assert response.ok and len(response.attempts) == 2
    trace = store.recent_request_traces()[0]
    assert trace["fallback"] is False
    assert trace["provider_fallback"] is False
    assert trace["model_fallback"] is False
    assert [a["attempt_number"] for a in trace["attempts"]] == [1, 2]
    stats = store.recent_model_stats()[("groq", "only")]
    assert stats["success_count"] == 1
    assert stats["failure_count"] == 1


def test_provider_wide_429_skips_sibling_models_and_uses_other_provider(
    tmp_path, hypothetical_account_approval,
):
    client = ScriptedClient({
        ("groq", "first"): [_http_error(429, retry_after="3600")],
        ("openrouter", "backup:free"): ["recovered"],
    })
    router, store = _router(
        tmp_path, client,
        _provider("groq", _model("first", priority=90), _model("never", priority=10), priority=90),
        _provider("openrouter", _model("backup:free"), priority=10),
        max_retries=3,
    )
    response = router.route(RouteRequest("hola", decompose=False))
    assert response.ok and response.provider == "openrouter"
    assert client.calls == [("groq", "first"), ("openrouter", "backup:free")]
    assert router.registry.all()[0].state.available is False
    trace = store.recent_request_traces()[0]
    assert trace["fallback"] is True
    assert trace["provider_fallback"] is True
    assert trace["model_fallback"] is False
    assert [(a["error_type"], a["error_code"], a["success"]) for a in trace["attempts"]] == [
        ("quota", 429, False), (None, None, True)
    ]


def test_strict_cost_ceiling_is_not_raised_after_failure(
    tmp_path, hypothetical_account_approval,
):
    client = ScriptedClient({
        ("openrouter", "cheap:free"): [RuntimeError("synthetic failure")],
    })
    router, store = _router(
        tmp_path, client,
        _provider("groq", _model("expensive", cost=16), priority=90),
        _provider("openrouter", _model("cheap:free", cost=5), priority=10),
    )
    response = router.route(RouteRequest("hola", decompose=False, max_strategic_cost=15))
    assert not response.ok and response.error == "all_attempts_failed"
    assert client.calls == [("openrouter", "cheap:free")]
    assert [(d.provider, d.model) for d in response.decisions] == [("openrouter", "cheap:free")]
    assert store.recent_request_traces()[0]["fallback"] is False


def test_mixed_model_failures_and_cross_provider_fallback_keep_metrics(
    tmp_path, hypothetical_account_approval,
):
    client = ScriptedClient({
        ("groq", "first"): [RuntimeError("synthetic rejection")],
        ("groq", "second"): [httpx.ReadTimeout("synthetic timeout")],
        ("openrouter", "third:free"): ["recovered"],
    })
    router, store = _router(
        tmp_path, client,
        _provider("groq", _model("first", priority=90), _model("second", priority=20), priority=90),
        _provider("openrouter", _model("third:free"), priority=10),
    )
    response = router.route(RouteRequest("hola", decompose=False))
    assert response.ok and response.provider == "openrouter"
    assert client.calls == [
        ("groq", "first"), ("groq", "second"), ("openrouter", "third:free")
    ]
    trace = store.recent_request_traces()[0]
    assert trace["fallback"] and trace["model_fallback"] and trace["provider_fallback"]
    assert [(a["provider"], a["error_type"], a["success"]) for a in trace["attempts"]] == [
        ("groq", "provider_error", False),
        ("groq", "timeout", False),
        ("openrouter", None, True),
    ]
    assert [a["attempt_number"] for a in trace["attempts"]] == [1, 2, 3]
    assert router.registry.all()[0].state.failure_count == 2
    assert router.registry.all()[1].state.success_count == 1
    stats = store.recent_model_stats()
    assert stats[("groq", "first")]["failure_count"] == 1
    assert stats[("groq", "second")]["failure_count"] == 1
    assert stats[("openrouter", "third:free")]["success_count"] == 1


def test_openrouter_two_explicit_free_models_recover_from_model_500(
    tmp_path, hypothetical_account_approval,
):
    """A single provider can recover from model failure, never from provider quota."""
    from dataclasses import replace
    client = ScriptedClient({
        ("openrouter", "free-primary:free"): [_http_error(500)],
        ("openrouter", "free-backup:free"): ["offline recovered"],
    })
    router, store = _router(
        tmp_path, client,
        _provider(
            "openrouter",
            _model("free-primary:free", priority=95),
            _model("free-backup:free", priority=60),
            replace(_model("paid-never", priority=50), billing_status="paid"),
            replace(_model("unknown-never", priority=40), billing_status="unknown"),
        ),
        max_retries=0,
    )
    response = router.route(RouteRequest("hola", decompose=False, application_name="offline"))
    assert response.ok and response.provider == "openrouter" and response.model == "free-backup:free"
    assert client.calls == [("openrouter", "free-primary:free"), ("openrouter", "free-backup:free")]
    assert [(d.provider, d.model) for d in response.decisions] == [
        ("openrouter", "free-primary:free"), ("openrouter", "free-backup:free")
    ]
    trace = store.recent_request_traces(application_name="offline")[0]
    assert trace["model_fallback"] is True and trace["provider_fallback"] is False


def test_openrouter_provider_wide_429_does_not_retry_other_models_on_same_provider(
    tmp_path, hypothetical_account_approval,
):
    client = ScriptedClient({
        ("openrouter", "free-primary:free"): [_http_error(429)],
        ("openrouter", "free-backup:free"): ["MUST_NOT_BE_USED"],
    })
    router, _ = _router(
        tmp_path, client,
        _provider("openrouter", _model("free-primary:free", priority=90), _model("free-backup:free", priority=30)),
        max_retries=2,
    )
    response = router.route(RouteRequest("hola", decompose=False))
    assert not response.ok and response.error == "all_attempts_failed"
    assert client.calls == [("openrouter", "free-primary:free")]
    assert router.registry.all()[0].state.available is False


def test_openrouter_429_falls_back_to_cloudflare_and_stays_cooling(
    tmp_path, hypothetical_account_approval,
):
    from time import time
    client = ScriptedClient({
        ("openrouter", "primary:free"): [_http_error(429)],
        ("cloudflare", "@cf/vendor/chat-1"): ["from cloudflare", "again"],
    })
    router, store = _router(
        tmp_path, client,
        _provider("openrouter", _model("primary:free", priority=90), priority=90),
        _provider("cloudflare", _model("@cf/vendor/chat-1"), priority=10),
        max_retries=1,
    )
    first = router.route(RouteRequest("hola", decompose=False))
    assert first.ok and first.provider == "cloudflare"
    assert first.text == "from cloudflare"
    assert client.calls == [
        ("openrouter", "primary:free"), ("cloudflare", "@cf/vendor/chat-1"),
    ]
    openrouter = next(p for p in router.registry.all() if p.spec.id == "openrouter")
    assert openrouter.state.available is False
    assert openrouter.state.cooldown_until > time() + 800
    assert store.load_provider_runtime("openrouter")["cooldown_until"] > time() + 800

    second = router.route(RouteRequest("hola", decompose=False))
    assert second.ok and second.provider == "cloudflare"
    assert second.text == "again"
    # The second request skips the cooling provider instead of sending it 429 again.
    assert client.calls == [
        ("openrouter", "primary:free"),
        ("cloudflare", "@cf/vendor/chat-1"),
        ("cloudflare", "@cf/vendor/chat-1"),
    ]

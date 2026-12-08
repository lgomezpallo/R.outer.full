"""Offline: a missing stronger model becomes smaller subtasks.

Routing, planning and composition are synthetic. No provider, probe, billing or
network call is involved; the free-pool gate itself is exercised, not mocked.
"""
from router import Router, RouteRequest
from router.orchestrator import SMALL_SUBTASK_CHARS, Orchestrator


class FakeClient:
    def __init__(self):
        self.calls = []

    def complete(self, provider, model, req):
        self.calls.append((provider.spec.id, model, req.task[:40]))
        return "ok", {"ok": True}


def _router():
    router = Router(FakeClient(), max_retries=0)
    router.add_provider("Groq", "synthetic")
    return router


def test_unavailable_model_class_is_reported_as_shortage():
    router = _router()
    # No built-in is a "frontier" model, so the free pool cannot serve the
    # request whole; a "strong" free model does exist.
    assert router.decomposition_shortage(
        RouteRequest("tarea", preferred_model_class="frontier")
    ) == "preferred_model_class_unavailable"
    assert router.decomposition_shortage(
        RouteRequest("tarea", preferred_model_class="strong")
    ) is None


def test_images_are_never_treated_as_a_shortage():
    router = _router()
    assert router.decomposition_shortage(RouteRequest(
        "describí",
        images=("data:image/png;base64,AAAA",),
        preferred_model_class="frontier",
    )) is None


def test_shortage_splits_instead_of_answering_whole():
    result = _router().process(RouteRequest(
        "Resumí el informe", preferred_model_class="frontier", max_subtasks=4,
    ))
    assert result.ok
    assert "plan" in [attempt.phase for attempt in result.attempts]
    assert result.raw["orchestration"]["decompose_reason"] == "preferred_model_class_unavailable"


def test_available_class_stays_direct():
    result = _router().process(RouteRequest("hola", preferred_model_class="strong"))
    assert result.ok
    assert [attempt.phase for attempt in result.attempts] == ["direct"]


def test_explicit_decision_wins_over_shortage():
    result = _router().process(RouteRequest(
        "hola", preferred_model_class="frontier", decompose=False,
    ))
    assert [attempt.phase for attempt in result.attempts] == ["direct"]


def test_fallback_plan_slices_one_oversized_item():
    plan = Orchestrator(_router())._fallback_plan(
        RouteRequest("palabra " * 400, max_subtasks=8)
    )
    assert len(plan.subtasks) > 1
    assert all(len(item.task) <= SMALL_SUBTASK_CHARS for item in plan.subtasks)
    assert [item.id for item in plan.subtasks] == [
        f"s{i}" for i in range(1, len(plan.subtasks) + 1)
    ]

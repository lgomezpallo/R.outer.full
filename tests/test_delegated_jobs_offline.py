"""Offline: delegated jobs stay a contract until a transport is configured.

No GitHub call, no token, no endpoint: only validation, the state machine and
local persistence are exercised.
"""
import pytest

from router.jobs import (
    DISPATCHED,
    FAILED,
    RUNNING,
    SUCCEEDED,
    DelegatedJobs,
    Job,
    JobRequest,
    JobUnavailable,
    job_from_dict,
    job_to_dict,
)
from router.storage import RouterStore


class FakeTransport:
    def __init__(self, statuses=None, fail_dispatch=False):
        self.dispatched = []
        self.statuses = statuses or {}
        self.fail_dispatch = fail_dispatch

    def dispatch(self, job):
        if self.fail_dispatch:
            raise RuntimeError("runner unavailable")
        self.dispatched.append(job.id)
        return f"external-{len(self.dispatched)}"

    def poll(self, external_id):
        return self.statuses.get(external_id, {})


ARTIFACT = {
    "name": "output.bin",
    "media_type": "application/octet-stream",
    "size_bytes": 12,
    "sha256": "a" * 64,
    "location": "https://example.invalid/artifact",
}


def test_nothing_runs_without_a_configured_transport():
    jobs = DelegatedJobs()
    assert jobs.configured is False
    with pytest.raises(JobUnavailable, match="job_transport_not_configured"):
        jobs.submit(JobRequest("build"))


def test_request_rejects_kinds_and_parameters_a_transport_cannot_carry():
    with pytest.raises(ValueError, match="invalid_job_kind"):
        JobRequest("Build APK")
    with pytest.raises(ValueError, match="job_parameter_looks_secret"):
        JobRequest("build", {"api_key": "must-not-travel"})
    with pytest.raises(ValueError, match="job_parameters_too_large"):
        JobRequest("build", {"items": ["x" * 500 for _ in range(40)]})
    with pytest.raises(ValueError, match="job_parameter_too_long"):
        JobRequest("build", {"note": "x" * 2_001})
    with pytest.raises(ValueError, match="invalid_job_timeout"):
        JobRequest("build", timeout_s=0)
    with pytest.raises(ValueError, match="job_parameter_not_json"):
        JobRequest("build", {"blob": object()})


def test_fingerprint_ignores_key_order_and_tracks_content():
    first = JobRequest("build", {"target": "release", "flavor": "free"}, ("app.bin",))
    second = JobRequest("build", {"flavor": "free", "target": "release"}, ("app.bin",))
    third = JobRequest("build", {"target": "debug", "flavor": "free"}, ("app.bin",))
    assert first.fingerprint == second.fingerprint
    assert first.fingerprint != third.fingerprint


def test_happy_path_is_dispatched_then_completed_with_an_artifact():
    transport = FakeTransport({})
    jobs = DelegatedJobs(transport)
    job = jobs.submit(JobRequest("build", {"target": "release"}))
    assert job.state == DISPATCHED and job.external_id == "external-1"
    transport.statuses["external-1"] = {"state": "running"}
    assert jobs.refresh(job.id).state == RUNNING
    transport.statuses["external-1"] = {"state": "succeeded", "artifacts": [ARTIFACT]}
    done = jobs.refresh(job.id)
    assert done.state == SUCCEEDED and done.terminal
    assert done.artifacts[0].name == "output.bin"
    assert done.artifacts[0].size_bytes == 12


def test_dispatch_failure_is_a_failed_job_not_an_exception():
    jobs = DelegatedJobs(FakeTransport(fail_dispatch=True))
    job = jobs.submit(JobRequest("build"))
    assert job.state == FAILED
    assert job.error == "dispatch_failed:RuntimeError"


def test_unknown_transport_state_never_advances_the_job():
    transport = FakeTransport({"external-1": {"state": "teleported"}})
    jobs = DelegatedJobs(transport)
    job = jobs.submit(JobRequest("build"))
    with pytest.raises(ValueError, match="unknown_transport_state"):
        jobs.refresh(job.id)
    assert job.state == DISPATCHED


def test_terminal_states_are_final_and_transitions_are_guarded():
    job = Job(request=JobRequest("build"))
    job.transition(DISPATCHED, external_id="x")
    job.transition(SUCCEEDED)
    assert job.transition(SUCCEEDED) is job  # idempotent refresh
    with pytest.raises(ValueError, match="illegal_job_transition"):
        job.transition(FAILED)
    with pytest.raises(ValueError, match="unknown_job_state"):
        job.transition("done")


def test_cancel_is_explicit_and_idempotent():
    jobs = DelegatedJobs(FakeTransport())
    job = jobs.submit(JobRequest("build"))
    assert jobs.cancel(job.id).state == "cancelled"
    assert jobs.cancel(job.id).state == "cancelled"


def test_jobs_survive_a_restart_through_the_local_store(tmp_path):
    store = RouterStore(tmp_path / "router.db")
    transport = FakeTransport({"external-1": {"state": "succeeded", "artifacts": [ARTIFACT]}})
    jobs = DelegatedJobs(transport, store=store)
    job = jobs.submit(JobRequest("build", {"target": "release"}, ("output.bin",)))
    jobs.refresh(job.id)

    restarted = DelegatedJobs(store=RouterStore(tmp_path / "router.db"))
    assert restarted.load() == 1
    restored = restarted.get(job.id)
    assert restored.state == SUCCEEDED
    assert restored.request.fingerprint == job.request.fingerprint
    assert restored.artifacts[0].sha256 == "a" * 64
    assert job_to_dict(restored) == job_to_dict(job_from_dict(job_to_dict(job)))

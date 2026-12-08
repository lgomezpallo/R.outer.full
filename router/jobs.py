"""Delegated work: heavy jobs that must not run on this VM.

The Router decides *what* must be produced; an injectable transport executes it
elsewhere (a GitHub Actions runner, a local queue, a future backend). This module
owns only the contract, the validated parameters and the state machine.

It ships NO transport, NO endpoint and NO credential. Without an explicitly
configured transport every submission fails closed instead of guessing, and no
parameter may carry a secret toward the external executor.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import json
import math
import re
from threading import RLock
from typing import Any, Mapping, Protocol
from uuid import uuid4

KIND_PATTERN = re.compile(r"^[a-z][a-z0-9_-]{0,63}$")
KEY_PATTERN = re.compile(r"^[A-Za-z][A-Za-z0-9_.-]{0,64}$")
ARTIFACT_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,119}$")
MEDIA_TYPE_PATTERN = re.compile(r"^[a-z0-9][a-z0-9!#$&^_.+-]{0,63}/[A-Za-z0-9][A-Za-z0-9!#$&^_.+-]{0,63}$")

PARAMETERS_LIMIT_BYTES = 16_384
MIN_TIMEOUT_S = 1
MAX_TIMEOUT_S = 3_600
MAX_ARTIFACTS = 32
MAX_TEXT_LENGTH = 2_000
# A delegated job must never become a way to ship credentials to an external
# runner: parameters are data, not a secret channel.
FORBIDDEN_KEY_TOKENS = (
    "token", "secret", "password", "passwd", "apikey", "api_key",
    "authorization", "credential", "private_key", "passphrase",
)

PENDING = "pending"
DISPATCHED = "dispatched"
RUNNING = "running"
SUCCEEDED = "succeeded"
FAILED = "failed"
CANCELLED = "cancelled"
EXPIRED = "expired"

TERMINAL_STATES = frozenset({SUCCEEDED, FAILED, CANCELLED, EXPIRED})
LEGAL_TRANSITIONS: dict[str, frozenset[str]] = {
    PENDING: frozenset({DISPATCHED, FAILED, CANCELLED}),
    DISPATCHED: frozenset({RUNNING, SUCCEEDED, FAILED, EXPIRED, CANCELLED}),
    RUNNING: frozenset({SUCCEEDED, FAILED, EXPIRED, CANCELLED}),
    SUCCEEDED: frozenset(),
    FAILED: frozenset(),
    CANCELLED: frozenset(),
    EXPIRED: frozenset(),
}


class JobUnavailable(RuntimeError):
    """Raised when the deployment has no executor; never silently degraded."""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _json_safe(value: Any, depth: int = 0) -> Any:
    """Reject anything a JSON transport cannot carry unambiguously."""
    if depth > 6:
        raise ValueError("job_parameters_too_deep")
    if value is None or isinstance(value, bool) or isinstance(value, int):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("job_parameter_not_finite")
        return value
    if isinstance(value, str):
        if len(value) > MAX_TEXT_LENGTH:
            raise ValueError("job_parameter_too_long")
        return value
    if isinstance(value, (list, tuple)):
        return [_json_safe(item, depth + 1) for item in value]
    if isinstance(value, Mapping):
        checked: dict[str, Any] = {}
        for key, item in value.items():
            if not isinstance(key, str) or not KEY_PATTERN.match(key):
                raise ValueError("invalid_job_parameter_key")
            if any(token in key.casefold() for token in FORBIDDEN_KEY_TOKENS):
                raise ValueError("job_parameter_looks_secret")
            checked[key] = _json_safe(item, depth + 1)
        return checked
    raise ValueError("job_parameter_not_json")


@dataclass(frozen=True)
class JobRequest:
    """A validated, JSON-only description of external work."""

    kind: str
    parameters: Mapping[str, Any] = field(default_factory=dict)
    expected_artifacts: tuple[str, ...] = ()
    timeout_s: int = 900

    def __post_init__(self) -> None:
        if not isinstance(self.kind, str) or not KIND_PATTERN.match(self.kind):
            raise ValueError("invalid_job_kind")
        if not isinstance(self.parameters, Mapping):
            raise ValueError("invalid_job_parameters")
        canonical = json.dumps(
            _json_safe(self.parameters), sort_keys=True, separators=(",", ":"), ensure_ascii=False
        )
        if len(canonical.encode("utf-8")) > PARAMETERS_LIMIT_BYTES:
            raise ValueError("job_parameters_too_large")
        if type(self.timeout_s) is not int or not (MIN_TIMEOUT_S <= self.timeout_s <= MAX_TIMEOUT_S):
            raise ValueError("invalid_job_timeout")
        names = tuple(self.expected_artifacts or ())
        if len(names) > MAX_ARTIFACTS:
            raise ValueError("too_many_expected_artifacts")
        for name in names:
            if not isinstance(name, str) or not ARTIFACT_PATTERN.match(name):
                raise ValueError("invalid_artifact_name")
        object.__setattr__(self, "parameters", json.loads(canonical))
        object.__setattr__(self, "expected_artifacts", names)
        object.__setattr__(self, "_canonical", canonical)

    @property
    def canonical_parameters(self) -> str:
        return self._canonical

    @property
    def fingerprint(self) -> str:
        """Stable identity of the requested work, for idempotent submission."""
        material = json.dumps(
            {
                "kind": self.kind,
                "parameters": self.canonical_parameters,
                "expected_artifacts": list(self.expected_artifacts),
                "timeout_s": self.timeout_s,
            },
            sort_keys=True,
            separators=(",", ":"),
        )
        return hashlib.sha256(material.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class JobArtifact:
    """An artifact produced elsewhere; only its description is stored here."""

    name: str
    media_type: str
    size_bytes: int
    sha256: str
    location: str

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not ARTIFACT_PATTERN.match(self.name):
            raise ValueError("invalid_artifact_name")
        if not isinstance(self.media_type, str) or not MEDIA_TYPE_PATTERN.match(self.media_type):
            raise ValueError("invalid_artifact_media_type")
        if type(self.size_bytes) is not int or self.size_bytes < 0:
            raise ValueError("invalid_artifact_size")
        if not isinstance(self.sha256, str) or not re.fullmatch(r"[0-9a-f]{64}", self.sha256):
            raise ValueError("invalid_artifact_digest")
        if not isinstance(self.location, str) or not (0 < len(self.location) <= MAX_TEXT_LENGTH):
            raise ValueError("invalid_artifact_location")


@dataclass
class Job:
    request: JobRequest
    id: str = field(default_factory=lambda: uuid4().hex)
    state: str = PENDING
    external_id: str | None = None
    attempts: int = 0
    artifacts: tuple[JobArtifact, ...] = ()
    error: str | None = None
    created_at: str = field(default_factory=_now)
    updated_at: str = field(default_factory=_now)

    @property
    def terminal(self) -> bool:
        return self.state in TERMINAL_STATES

    def transition(
        self,
        state: str,
        *,
        external_id: str | None = None,
        error: str | None = None,
        artifacts: tuple[JobArtifact, ...] = (),
    ) -> "Job":
        """Move to a legal state; repeating the current state is a no-op."""
        if state not in LEGAL_TRANSITIONS:
            raise ValueError(f"unknown_job_state:{state}")
        if state == self.state:
            return self
        if state not in LEGAL_TRANSITIONS[self.state]:
            raise ValueError(f"illegal_job_transition:{self.state}->{state}")
        self.state = state
        self.updated_at = _now()
        if external_id is not None:
            self.external_id = str(external_id)
            self.attempts += 1
        if error is not None:
            self.error = str(error)[:MAX_TEXT_LENGTH]
        if artifacts:
            if len(artifacts) > MAX_ARTIFACTS:
                raise ValueError("too_many_artifacts")
            self.artifacts = tuple(artifacts)
        return self


class JobTransport(Protocol):
    """Execution boundary. Implementations live outside this module."""

    def dispatch(self, job: Job) -> str: ...

    def poll(self, external_id: str | None) -> dict: ...


def _artifact_from(payload: Mapping[str, Any]) -> JobArtifact:
    if not isinstance(payload, Mapping):
        raise ValueError("invalid_artifact_payload")
    return JobArtifact(
        name=payload.get("name"),
        media_type=payload.get("media_type"),
        size_bytes=payload.get("size_bytes"),
        sha256=payload.get("sha256"),
        location=payload.get("location"),
    )


def job_to_dict(job: Job) -> dict:
    """Serializable record: no parameters beyond the validated ones, no secrets."""
    return {
        "id": job.id,
        "kind": job.request.kind,
        "parameters": dict(job.request.parameters),
        "expected_artifacts": list(job.request.expected_artifacts),
        "timeout_s": job.request.timeout_s,
        "state": job.state,
        "external_id": job.external_id,
        "attempts": job.attempts,
        "artifacts": [
            {
                "name": item.name,
                "media_type": item.media_type,
                "size_bytes": item.size_bytes,
                "sha256": item.sha256,
                "location": item.location,
            }
            for item in job.artifacts
        ],
        "error": job.error,
        "created_at": job.created_at,
        "updated_at": job.updated_at,
    }


def job_from_dict(data: Mapping[str, Any]) -> Job:
    """Restore a persisted job through the same validation as a new one."""
    request = JobRequest(
        kind=data.get("kind"),
        parameters=data.get("parameters") or {},
        expected_artifacts=tuple(data.get("expected_artifacts") or ()),
        timeout_s=data.get("timeout_s", 900),
    )
    state = data.get("state")
    if state not in LEGAL_TRANSITIONS:
        raise ValueError(f"unknown_job_state:{state}")
    job = Job(request=request, id=str(data.get("id") or uuid4().hex), state=state)
    job.external_id = data.get("external_id")
    job.attempts = int(data.get("attempts") or 0)
    job.artifacts = tuple(_artifact_from(item) for item in data.get("artifacts") or ())
    job.error = data.get("error")
    job.created_at = str(data.get("created_at") or job.created_at)
    job.updated_at = str(data.get("updated_at") or job.updated_at)
    return job


class DelegatedJobs:
    """Registry and state machine for externally executed work."""

    def __init__(self, transport: JobTransport | None = None, store=None) -> None:
        self.transport = transport
        self.store = store
        self._jobs: dict[str, Job] = {}
        self._lock = RLock()

    @property
    def configured(self) -> bool:
        return self.transport is not None

    def submit(self, request: JobRequest) -> Job:
        if not isinstance(request, JobRequest):
            raise ValueError("invalid_job_request")
        if self.transport is None:
            raise JobUnavailable("job_transport_not_configured")
        job = Job(request=request)
        with self._lock:
            self._jobs[job.id] = job
        try:
            external_id = self.transport.dispatch(job)
        except Exception as exc:  # a transport outage is a job failure, not a router crash
            job.transition(FAILED, error=f"dispatch_failed:{type(exc).__name__}")
            self._persist(job)
            return job
        job.transition(DISPATCHED, external_id=external_id)
        self._persist(job)
        return job

    def get(self, job_id: str) -> Job:
        with self._lock:
            job = self._jobs.get(job_id)
        if job is None:
            raise KeyError("unknown_job")
        return job

    def list(self, *, states: frozenset[str] | None = None, limit: int = 100) -> list[Job]:
        with self._lock:
            jobs = list(self._jobs.values())
        if states is not None:
            jobs = [job for job in jobs if job.state in states]
        jobs.sort(key=lambda job: (job.created_at, job.id), reverse=True)
        return jobs[: max(1, limit)]

    def cancel(self, job_id: str) -> Job:
        job = self.get(job_id)
        if job.terminal:
            return job
        job.transition(CANCELLED, error="cancelled_by_caller")
        self._persist(job)
        return job

    def refresh(self, job_id: str) -> Job:
        """Ask the transport once; unknown answers never advance the job."""
        job = self.get(job_id)
        if job.terminal or self.transport is None:
            return job
        status = self.transport.poll(job.external_id) or {}
        state = str(status.get("state") or "")
        if state == RUNNING:
            job.transition(RUNNING)
        elif state == SUCCEEDED:
            artifacts = tuple(
                _artifact_from(item) for item in status.get("artifacts") or ()
            )
            job.transition(SUCCEEDED, artifacts=artifacts)
        elif state == FAILED:
            job.transition(FAILED, error=str(status.get("error") or "transport_failed"))
        elif state == EXPIRED:
            job.transition(EXPIRED, error=str(status.get("error") or "transport_expired"))
        elif state == "":
            return job
        else:
            raise ValueError(f"unknown_transport_state:{state}")
        self._persist(job)
        return job

    def _persist(self, job: Job) -> None:
        if self.store is None:
            return
        self.store.save_delegated_job(job_to_dict(job))

    def load(self) -> int:
        """Hydrate from the local store; in-memory jobs win on conflict."""
        if self.store is None:
            return 0
        loaded = 0
        for record in self.store.load_delegated_jobs():
            try:
                job = job_from_dict(record)
            except (KeyError, TypeError, ValueError):
                continue
            with self._lock:
                self._jobs.setdefault(job.id, job)
            loaded += 1
        return loaded

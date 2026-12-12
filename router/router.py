from __future__ import annotations
from dataclasses import replace
import json
from time import perf_counter
from uuid import uuid4
import httpx
from .billing import offline_only
from .catalog import ProviderCatalog
from .client import ProviderClient, finish_reason_from
from .fallback_policy import retry_after_seconds
from .orchestrator import Orchestrator
from .modality_contract import completion_transport_error
from .registry import ProviderRegistry, RegisteredProvider
from .selector import billing_ineligibility_reason, effective_required_capabilities, ineligibility_reason, rank
from .storage import RouterStore
from .types import Attempt, ProviderCredential, RouteRequest, RouteResponse

class Router:
    def __init__(
        self,
        client: ProviderClient | None = None,
        max_retries: int = 1,
        catalog: ProviderCatalog | None = None,
        store: RouterStore | None = None,
    ) -> None:
        self.registry = ProviderRegistry(catalog)
        self.catalog = self.registry.catalog
        self.client = client or ProviderClient()
        self.max_retries = max(0, max_retries)
        self.store = store
        self.orchestrator = Orchestrator(self)


    def add_provider(
        self,
        name: str,
        api_key: str,
        *,
        persist: bool = False,
        discover: bool = True,
    ) -> RegisteredProvider:
        registered = self.registry.add(ProviderCredential(name, api_key))
        if persist and self.store is not None:
            self.store.save_credential(registered.spec.id, api_key)
        if discover and not offline_only() and registered.spec.discover_models and (
            hasattr(self.client, "discover_inventory") or hasattr(self.client, "discover_models")
        ):
            try:
                if hasattr(self.client, "discover_inventory"):
                    model_ids, billing_statuses = self.client.discover_inventory(registered)
                    # An empty but successfully returned inventory revokes stale
                    # discovery provenance and pricing; an exception does not.
                    snapshot_received = True
                    snapshot_source = "client_discover_inventory"
                else:
                    model_ids = self.client.discover_models(registered)
                    snapshot_source = "legacy_discover_models"
                    billing_statuses = {}
                    snapshot_received = bool(model_ids)
                if snapshot_received:
                    registered.spec = self.catalog.merge_discovered_models(
                        registered.spec.id, model_ids, billing_statuses, source=snapshot_source
                    )
            except Exception:
                # A failed refresh cannot preserve old "free" approval from a
                # previously successful OpenRouter price snapshot. An endpoint
                # outage, malformed response or changed pricing must not cause
                # stale cached billing evidence to authorize a new inference.
                # Keep the models for diagnostics; the next successful refresh
                # can reclassify them. Offline mode never refreshes or routes.
                if (registered.spec.id == "openrouter"
                        and registered.spec.last_inventory_source == "client_discover_inventory"):
                    invalidated = replace(
                        registered.spec,
                        models=tuple(
                            replace(model, billing_status="unknown", discovered_in_last_snapshot=False)
                            if model.billing_status == "free" else model
                            for model in registered.spec.models
                        ),
                    )
                    registered.spec = self.catalog.put(invalidated)
        self._hydrate_provider_metrics(registered)
        return registered


    def load_persisted_providers(self) -> int:
        if self.store is None:
            return 0
        loaded = 0
        for credential in self.store.load_credentials():
            try:
                self.add_provider(credential.provider_id, credential.api_key, persist=False, discover=True)
                loaded += 1
            except ValueError:
                continue
        return loaded


    def _hydrate_provider_metrics(self, provider: RegisteredProvider) -> None:
        if self.store is None:
            return
        runtime = self.store.load_provider_runtime(provider.spec.id)
        if runtime:
            provider.state.success_count = int(runtime["success_count"])
            provider.state.failure_count = int(runtime["failure_count"])
            provider.state.ewma_latency_ms = runtime["ewma_latency_ms"]
            provider.state.cooldown_until = float(runtime["cooldown_until"] or 0)
            provider.state.last_error = runtime["last_error"]
            provider.state.health_ok = runtime["health_ok"]
            provider.state.cooldown_strikes = int(runtime.get("cooldown_strikes", 0) or 0)
            provider.state.last_failure_kind = runtime.get("last_failure_kind")
        for model_id, saved in self.store.load_model_runtime(provider.spec.id).items():
            model_state = provider.state.model(model_id)
            model_state.cooldown_until = float(saved["cooldown_until"] or 0)
            model_state.cooldown_strikes = int(saved["cooldown_strikes"] or 0)
            model_state.last_error = saved["last_error"]
        stats = self.store.recent_model_stats()
        for model in provider.spec.models:
            item = stats.get((provider.spec.id, model.id))
            if not item:
                continue
            state = provider.state.model(model.id)
            state.success_count = int(item["success_count"])
            state.failure_count = int(item["failure_count"])
            # No successful completions means latency is unknown, not zero
            # and not the duration of an HTTP error/timeout.
            state.ewma_latency_ms = item["latency_ms"]


    def decomposition_shortage(self, req: RouteRequest) -> str | None:
        """Report when the explicitly free pool cannot serve a request whole.

        A caller asking for a model class (for example "strong") gets evidence,
        not silence: when no explicitly free, currently eligible model has that
        class, the task is split so the free pool answers the parts, instead of
        being silently downgraded to one weaker whole-task answer. Splitting
        creates no capability; it only redistributes the work.
        """
        if req.images or not req.preferred_model_class or offline_only():
            return None
        probe = replace(req, required_capabilities=effective_required_capabilities(req))
        for provider in self.registry.all():
            for model in provider.spec.models:
                if model.model_class != req.preferred_model_class:
                    continue
                if ineligibility_reason(provider, model, probe) is None:
                    return None
        return "preferred_model_class_unavailable"

    def process(self, req: RouteRequest) -> RouteResponse:
        # A specialist artifact must not trigger a chat-based planner first.
        unsupported = completion_transport_error(req)
        if unsupported is not None:
            return RouteResponse(False, None, None, None, [], [], unsupported)
        return self.orchestrator.process(req)


    def _classify_failure(self, exc: Exception) -> tuple[bool, bool, str, int | None, float]:
        retryable = isinstance(exc, (httpx.TimeoutException, httpx.TransportError))
        # A single model timeout is not evidence that its entire platform failed.
        provider_wide = isinstance(exc, httpx.ConnectError)
        error_type = "unreachable" if isinstance(exc, httpx.TransportError) else "provider_error"
        error_code: int | None = None
        cooldown = 60.0 if retryable else 0.0

        if isinstance(exc, httpx.TimeoutException):
            error_type = "timeout"
            error_code = 408
            cooldown = 60.0

        if isinstance(exc, httpx.HTTPStatusError):
            status = exc.response.status_code
            error_code = status
            retryable = status in {408, 409, 429, 500, 502, 503, 504}
            provider_wide = status in {401, 402, 403, 429}
            if status == 429:
                error_type, cooldown = "quota", 15 * 60.0
            elif status == 402:
                error_type, cooldown = "payment", 30 * 60.0
            elif status in {408, 504}:
                error_type, cooldown = "timeout", 60.0
            elif status >= 500:
                error_type, cooldown = "server", 2 * 60.0
            elif status in {401, 403}:
                error_type, cooldown = "rejected", 10 * 60.0
            else:
                error_type, cooldown = "invalid", 2 * 60.0

            # A provider-supplied quota/service recovery window takes priority
            # over the generic cooldown. Never immediately retry the same
            # model when a 503 explicitly asks us to wait. The next ranked
            # model can still be tried, subject to its independent billing gate.
            if status in {429, 503}:
                retry_after = retry_after_seconds(exc.response.headers.get("retry-after"))
                if retry_after is not None and retry_after > 0:
                    cooldown = max(cooldown, retry_after)
                    retryable = False

        return retryable, provider_wide, error_type, error_code, cooldown


    def route(self, req: RouteRequest, phase: str = "execute") -> RouteResponse:
        # This executor only returns chat text, not image/audio artifacts.
        unsupported = completion_transport_error(req)
        if unsupported is not None:
            return RouteResponse(False, None, None, None, [], [], unsupported)
        # The offline release switch must block dispatch even when a caller
        # injects a custom client that bypasses ProviderClient's transport guard.
        # This also prevents simulated/custom capability clients from being
        # accidentally used as a production escape hatch.
        if offline_only():
            # Preserve the existing /route offline response contract while
            # preventing injected clients from dispatching any inference.
            return RouteResponse(False, None, None, None, [], [], "no_eligible_provider")
        # Keep direct Python callers as safe as /route: an image cannot be
        # silently dispatched to a text-only model or lose its modality on fallback.
        required = effective_required_capabilities(req)
        if required != req.required_capabilities:
            req = replace(req, required_capabilities=required)
        decisions = rank(self.registry.all(), req)
        if not decisions:
            return RouteResponse(False, None, None, None, [], [], "no_eligible_provider")

        # Preserve global model ranking; only skip a full provider after a provider-wide failure.
        request_id = str(uuid4())
        attempts: list[Attempt] = []
        by_id = {p.spec.id: p for p in self.registry.all()}
        blocked_providers: set[str] = set()

        for decision in decisions:
            if decision.provider in blocked_providers:
                continue
            # Ranking is advisory, not authorization. Recheck capability,
            # cooldown and billing eligibility immediately before dispatch,
            # including for injected clients that bypass the last-mile gate.
            provider = by_id.get(decision.provider)
            if provider is None:
                continue
            model_spec = next((m for m in provider.spec.models if m.id == decision.model), None)
            if model_spec is None or ineligibility_reason(provider, model_spec, req) is not None:
                continue
            for attempt_index in range(self.max_retries + 1):
                # Recheck on every retry/fallback: catalog, capability evidence,
                # cooldowns and account authorization may change after ranking.
                model_spec = next((m for m in provider.spec.models if m.id == decision.model), None)
                if model_spec is None or ineligibility_reason(provider, model_spec, req) is not None:
                    break
                started = perf_counter()
                try:
                    text, raw = self.client.complete(provider, decision.model, req)
                    latency = int((perf_counter() - started) * 1000)
                    provider.state.mark_success(decision.model, latency)
                    if self.store is not None:
                        self.store.save_provider_runtime(provider.spec.id, provider.state)
                        self.store.save_model_runtime(provider.spec.id, decision.model, provider.state.model(decision.model))
                    finish_reason = finish_reason_from(raw)
                    attempts.append(Attempt(
                        decision.provider, decision.model, True, latency,
                        phase=phase, finish_reason=finish_reason,
                    ))
                    if self.store is not None:
                        self.store.record_metric(
                            request_id=request_id,
                            application_name=req.application_name,
                            provider_id=decision.provider,
                            model_id=decision.model,
                            phase=phase,
                            attempt_number=len(attempts),
                            latency_ms=latency,
                            success=True,
                        )
                    return RouteResponse(
                        True, text, decision.provider, decision.model,
                        attempts, decisions, raw=raw, finish_reason=finish_reason,
                    )
                except (httpx.TimeoutException, httpx.HTTPError, RuntimeError, KeyError, IndexError, TypeError, ValueError) as exc:
                    latency = int((perf_counter() - started) * 1000)
                    error = f"{type(exc).__name__}: {exc}"
                    retryable, provider_wide, error_type, error_code, cooldown = self._classify_failure(exc)
                    # OpenRouter counts failed free requests against its
                    # daily allowance. HTTP 408/409 may also represent a processed
                    # POST, not just 5xx or lost responses. Avoid repeating
                    # the same free model after any HTTP error or ambiguous
                    # transport failure; try another eligible free model.
                    # Other providers retain their normal retry policy.
                    if (provider.spec.id == "openrouter"
                            and (decision.model.endswith(":free") or decision.model == "openrouter/free")
                            and (isinstance(exc, httpx.HTTPStatusError)
                                 or isinstance(exc, httpx.TransportError))):
                        retryable = False
                    attempts.append(Attempt(decision.provider, decision.model, False, latency, error, phase))
                    if self.store is not None:
                        self.store.record_metric(
                            request_id=request_id,
                            application_name=req.application_name,
                            provider_id=decision.provider,
                            model_id=decision.model,
                            phase=phase,
                            attempt_number=len(attempts),
                            latency_ms=latency,
                            success=False,
                            error_type=error_type,
                            error_code=error_code,
                        )
                    if retryable and attempt_index < self.max_retries and not provider_wide:
                        # Each failed transport attempt is a reliability sample,
                        # even when a later retry succeeds. Do not start cooldown
                        # until retries are exhausted. Keep in-memory observations
                        # consistent with request_metrics after a restart.
                        provider.state.mark_failure(
                            decision.model, error, 0.0,
                            failure_kind=error_type, provider_wide=False,
                        )
                        # Persist each failed retry immediately. If the process
                        # stops before its next attempt, request_metrics already
                        # contains the failure; provider_runtime must not lag
                        # behind the durable model observations after restart.
                        if self.store is not None:
                            self.store.save_provider_runtime(provider.spec.id, provider.state)
                            self.store.save_model_runtime(
                                provider.spec.id, decision.model,
                                provider.state.model(decision.model),
                            )
                        continue
                    provider.state.mark_failure(
                        decision.model,
                        error,
                        cooldown,
                        failure_kind=error_type,
                        provider_wide=provider_wide,
                    )
                    if self.store is not None:
                        self.store.save_provider_runtime(provider.spec.id, provider.state)
                        self.store.save_model_runtime(provider.spec.id, decision.model, provider.state.model(decision.model))
                    if provider_wide:
                        blocked_providers.add(decision.provider)
                    break

        return RouteResponse(
            False, None, None, None, attempts, decisions,
            "all_attempts_failed" if attempts else "no_eligible_provider",
        )


    def supports_streaming(self) -> bool:
        """Whether this deployment can hand tokens over while they arrive."""
        return hasattr(self.client, "stream") and not offline_only()


    def stream(self, req: RouteRequest):
        """Yield live answer events in the same ranking order as route().

        Eligibility, cooldown and fallback rules are the same. The difference
        is that text leaves as it arrives. Decomposition is skipped here: a
        planner call before the first token would stall the stream.
        Events: {"delta": str}, {"finish": reason|None} or {"ok": False}.
        """
        unsupported = completion_transport_error(req)
        if unsupported is not None or offline_only():
            yield {"ok": False, "error": unsupported or "no_eligible_provider"}
            return
        required = effective_required_capabilities(req)
        if required != req.required_capabilities:
            req = replace(req, required_capabilities=required)
        decisions = rank(self.registry.all(), req)
        if not decisions:
            yield {"ok": False, "error": "no_eligible_provider"}
            return

        request_id = str(uuid4())
        by_id = {p.spec.id: p for p in self.registry.all()}
        blocked_providers: set[str] = set()
        attempt_number = 0

        for decision in decisions:
            if decision.provider in blocked_providers:
                continue
            provider = by_id.get(decision.provider)
            if provider is None:
                continue
            model_spec = next((m for m in provider.spec.models if m.id == decision.model), None)
            if model_spec is None or ineligibility_reason(provider, model_spec, req) is not None:
                continue
            for attempt_index in range(self.max_retries + 1):
                # Same last-mile recheck as route(): catalog, evidence,
                # cooldowns and billing may change after ranking.
                model_spec = next((m for m in provider.spec.models if m.id == decision.model), None)
                if model_spec is None or ineligibility_reason(provider, model_spec, req) is not None:
                    break
                started = perf_counter()
                sent = 0
                finish_reason: str | None = None
                attempt_number += 1
                try:
                    for kind, payload in self.client.stream(provider, decision.model, req):
                        if kind == "delta":
                            sent += 1
                            yield {"delta": payload}
                        elif kind == "finish":
                            finish_reason = payload
                    if sent == 0:
                        raise RuntimeError("empty_provider_response")
                    latency = int((perf_counter() - started) * 1000)
                    provider.state.mark_success(decision.model, latency)
                    if self.store is not None:
                        self.store.save_provider_runtime(provider.spec.id, provider.state)
                        self.store.save_model_runtime(
                            provider.spec.id, decision.model,
                            provider.state.model(decision.model),
                        )
                        self.store.record_metric(
                            request_id=request_id,
                            application_name=req.application_name,
                            provider_id=decision.provider,
                            model_id=decision.model,
                            phase="stream",
                            attempt_number=attempt_number,
                            latency_ms=latency,
                            success=True,
                        )
                    yield {"finish": finish_reason}
                    return
                except (httpx.TimeoutException, httpx.HTTPError, RuntimeError, KeyError, IndexError, TypeError, ValueError) as exc:
                    latency = int((perf_counter() - started) * 1000)
                    error = f"{type(exc).__name__}: {exc}"
                    retryable, provider_wide, error_type, error_code, cooldown = self._classify_failure(exc)
                    if (provider.spec.id == "openrouter"
                            and (decision.model.endswith(":free") or decision.model == "openrouter/free")
                            and (isinstance(exc, httpx.HTTPStatusError)
                                 or isinstance(exc, httpx.TransportError))):
                        retryable = False
                    if self.store is not None:
                        self.store.record_metric(
                            request_id=request_id,
                            application_name=req.application_name,
                            provider_id=decision.provider,
                            model_id=decision.model,
                            phase="stream",
                            attempt_number=attempt_number,
                            latency_ms=latency,
                            success=False,
                            error_type=error_type,
                            error_code=error_code,
                        )
                    provider.state.mark_failure(
                        decision.model,
                        error,
                        cooldown if (sent or not retryable or provider_wide) else 0.0,
                        failure_kind=error_type,
                        provider_wide=provider_wide,
                    )
                    if self.store is not None:
                        self.store.save_provider_runtime(provider.spec.id, provider.state)
                        self.store.save_model_runtime(
                            provider.spec.id, decision.model,
                            provider.state.model(decision.model),
                        )
                    if sent:
                        # Part of the answer already left. A second provider
                        # would glue two different answers together.
                        yield {"ok": False}
                        return
                    if retryable and attempt_index < self.max_retries and not provider_wide:
                        continue
                    if provider_wide:
                        blocked_providers.add(decision.provider)
                    break

        yield {
            "ok": False,
            "error": "all_attempts_failed" if attempt_number else "no_eligible_provider",
        }


    def verify_capability(self, provider_id: str, model_id: str, capability: str) -> dict:
        provider = next((item for item in self.registry.all() if item.spec.id == provider_id), None)
        if provider is None:
            raise ValueError("provider_not_registered")
        model_spec = next((model for model in provider.spec.models if model.id == model_id), None)
        if model_spec is None:
            raise ValueError("model_not_cataloged")

        # Active probes bypass normal ranking; enforce the same no-charge gate
        # BEFORE making any inference request, including admin-triggered audits.
        blocked = billing_ineligibility_reason(provider, model_spec)
        if blocked is not None:
            return {
                "provider": provider_id,
                "model": model_id,
                "capability": capability,
                "status": "inconclusive",
                "latency_ms": 0,
                "evidence": f"probe_blocked:{blocked}",
            }

        # Capability probes can be dispatched by injected clients as well.
        # Offline mode must be enforced before invoking any probe transport.
        if offline_only():
            return {
                "provider": provider_id,
                "model": model_id,
                "capability": capability,
                "status": "inconclusive",
                "latency_ms": 0,
                "evidence": "probe_blocked:offline_only",
            }

        started = perf_counter()
        if hasattr(self.client, "probe_capability"):
            try:
                probe = self.client.probe_capability(provider, model_id, capability)
                status = str(probe.get("status", "inconclusive"))
                if status not in {"verified", "unsupported", "inconclusive"}:
                    status = "inconclusive"
                evidence = str(probe.get("evidence", "active_probe"))[:500]
                http_status = probe.get("http_status")
            except Exception as exc:
                status = "inconclusive"
                if isinstance(exc, httpx.HTTPStatusError):
                    http_status = exc.response.status_code
                    evidence = f"probe_http_status:{http_status}"
                else:
                    evidence = f"probe_error:{type(exc).__name__}"
                    http_status = None
        else:
            probes = {
                "chat": ("Reply with exactly ROUTER_OK", lambda text: text.strip() == "ROUTER_OK"),
                "json": ('Return exactly this JSON object: {"router_ok":true}', lambda text: json.loads(text).get("router_ok") is True),
            }
            if capability not in probes:
                status = "inconclusive"
                evidence = "no_specific_probe_defined"
                http_status = None
            else:
                prompt, validator = probes[capability]
                req = RouteRequest(
                    task=prompt,
                    required_capabilities=frozenset({"chat"}),
                    decompose=False,
                    application_name="router-capability-probe",
                    timeout_s=20,
                )
                try:
                    text, _ = self.client.complete(provider, model_id, req)
                    ok = bool(validator(text))
                    status = "verified" if ok else "unsupported"
                    evidence = "specific_probe_passed" if ok else "specific_probe_failed"
                except Exception as exc:
                    status = "inconclusive"
                    evidence = f"probe_error:{type(exc).__name__}"
                http_status = None

        latency = int((perf_counter() - started) * 1000)
        # Every active probe is a measured attempt; a valid API response is not
        # evidence that the expected answer was correct.
        if self.store is not None and evidence != "no_specific_probe_defined":
            self.store.record_metric(
                request_id=f"capability-probe:{provider_id}:{model_id}:{int(started * 1000)}",
                application_name="router-capability-probe",
                provider_id=provider_id,
                model_id=model_id,
                phase=f"probe:{capability}",
                attempt_number=1,
                latency_ms=latency,
                success=(status == "verified"),
                error_type=None if status == "verified" else evidence.split(":", 1)[0],
                error_code=http_status if isinstance(http_status, int) else None,
            )
        updated = self.catalog.record_capability(provider_id, model_id, capability, status, evidence)
        provider.spec = updated
        result = {
            "provider": provider_id,
            "model": model_id,
            "capability": capability,
            "status": status,
            "latency_ms": latency,
            "evidence": evidence,
        }
        if isinstance(http_status, int):
            result["http_status"] = http_status
        return result


    def audit_provider_capabilities(self, provider_id: str, *, inconclusive_only: bool = False) -> dict:
        provider = next((item for item in self.registry.all() if item.spec.id == provider_id), None)
        if provider is None:
            raise ValueError("provider_not_registered")
        checks: list[dict] = []
        for model in provider.spec.models:
            existing = {item.capability: item.status for item in model.evidence}
            for capability in sorted(model.capabilities):
                if inconclusive_only and existing.get(capability) != "inconclusive":
                    continue
                checks.append(self.verify_capability(provider_id, model.id, capability))
        return {
            "provider": provider_id,
            "checks": checks,
            "verified": sum(1 for item in checks if item["status"] == "verified"),
            "unsupported": sum(1 for item in checks if item["status"] == "unsupported"),
            "inconclusive": sum(1 for item in checks if item["status"] == "inconclusive"),
        }



    def test_provider(self, provider_id: str) -> dict:
        provider = next((item for item in self.registry.all() if item.spec.id == provider_id), None)
        if provider is None:
            raise ValueError("provider_not_registered")
        candidates = [
            model for model in provider.spec.models
            if "chat" in model.capabilities
            and "chat" not in model.unsupported_capabilities
            and billing_ineligibility_reason(provider, model) is None
        ]
        if not candidates:
            return {
                "provider": provider_id,
                "status": "inconclusive",
                "reason": "no_billing_verified_chat_model",
                "health_status": provider.state.health_status,
                "checked": [],
            }
        candidates.sort(key=lambda model: (model.strategic_cost, -model.priority, model.id))
        checked: list[dict] = []
        best = None
        for model in candidates[:8]:
            result = self.verify_capability(provider_id, model.id, "chat")
            checked.append({
                "model": model.id,
                "status": result["status"],
                "latency_ms": result.get("latency_ms"),
                "http_status": result.get("http_status"),
                "evidence": result.get("evidence"),
            })
            if result["status"] == "verified":
                provider.state.mark_success(model.id, int(result.get("latency_ms", 0)))
                best = result
                break
            provider.state.mark_failure(
                model.id,
                result.get("evidence", result["status"]),
                60.0 if result["status"] == "inconclusive" else 120.0,
                failure_kind="provider_test",
            )
        if self.store is not None:
            self.store.save_provider_runtime(provider_id, provider.state)
        if best is None:
            last = checked[-1]
            return {
                "provider": provider_id,
                "status": "inconclusive",
                "model": last["model"],
                "latency_ms": last["latency_ms"],
                "evidence": last["evidence"],
                "health_status": provider.state.health_status,
                "success_rate": provider.state.success_rate,
                "checked": checked,
            }
        return {
            **best,
            "health_status": provider.state.health_status,
            "success_rate": provider.state.success_rate,
            "checked": checked,
        }


"""Central AIOrchestrator coordinating candidate routing, fallback execution, and health tracking."""

import asyncio
from collections.abc import AsyncIterator
import logging
import threading
import time
from datetime import UTC, datetime, timedelta
from typing import Any, TypeVar

from pydantic import BaseModel

from app.ai.adapters.base import BaseProviderAdapter, SchemaRepairNeededError
from app.ai.adapters.gemini_adapter import GeminiAdapter, get_task_hop_timeout
from app.ai.adapters.groq_adapter import GroqAdapter
from app.ai.adapters.openrouter_adapter import OpenRouterAdapter
from app.ai.errors import (
    AIAuthenticationError,
    AIConfigurationError,
    AIOutputValidationError,
    AIProviderError,
    AIProviderUnavailableError,
    AIRateLimitError,
    AISafetyError,
    AIServiceUnavailableError,
    AITimeoutError,
)
from app.ai.hub.crypto import sanitize_text
from app.ai.hub.models import ExecutionRequest, ExecutionResponse, UserAIProfile
from app.ai.hub.router import AIRouter, CandidateRoute
from app.ai.hub.types import AITaskType, CredentialHealth, ProviderType

logger = logging.getLogger("jobFinder.ai.orchestrator")

T = TypeVar("T", bound=BaseModel)


class HealthRegistry:
    """Thread-safe in-memory health and cooldown registry strictly partitioned by user and credential."""

    def __init__(self):
        self._lock = threading.Lock()
        # Key: (userId, credentialId, modelId) -> cooldown_until: datetime
        self._model_cooldowns: dict[tuple[str, str, str], datetime] = {}
        # Key: (userId, credentialId) -> CredentialHealth
        self._credential_status: dict[tuple[str, str], CredentialHealth] = {}
        # Key: (userId, credentialId) -> cooldown_until: datetime
        self._credential_cooldowns: dict[tuple[str, str], datetime] = {}

    def is_model_in_cooldown(self, user_id: str, credential_id: str, model_id: str) -> bool:
        """Check if model is currently in cooldown for this specific user and credential."""
        key = (user_id, credential_id, model_id)
        now = datetime.now(UTC)
        with self._lock:
            expiry = self._model_cooldowns.get(key)
            if not expiry:
                return False
            if now < expiry:
                return True
            self._model_cooldowns.pop(key, None)
            return False

    def set_model_cooldown(
        self,
        user_id: str,
        credential_id: str,
        model_id: str,
        duration_seconds: float = 60.0,
    ) -> None:
        """Put model into temporary cooldown for this specific user and credential."""
        key = (user_id, credential_id, model_id)
        expiry = datetime.now(UTC) + timedelta(seconds=duration_seconds)
        with self._lock:
            self._model_cooldowns[key] = expiry
        logger.info(
            f"[HEALTH_COOLDOWN] Cooldown set for user={user_id} cred={credential_id} model={model_id} for {duration_seconds}s"
        )

    def set_credential_health(
        self,
        user_id: str,
        credential_id: str,
        status: CredentialHealth,
        duration_seconds: float = 60.0,
    ) -> None:
        """Set credential health status for this specific user."""
        key = (user_id, credential_id)
        with self._lock:
            self._credential_status[key] = status
            if status in (
                CredentialHealth.COOLDOWN,
                CredentialHealth.QUOTA_EXHAUSTED,
                CredentialHealth.INVALID_KEY,
                CredentialHealth.CONFIG_ERROR,
            ):
                self._credential_cooldowns[key] = datetime.now(UTC) + timedelta(
                    seconds=duration_seconds
                )
            else:
                self._credential_cooldowns.pop(key, None)
        logger.info(
            f"[CREDENTIAL_HEALTH] Health set for user={user_id} cred={credential_id}: {status.value}"
        )

    def get_credential_health(self, user_id: str, credential_id: str) -> CredentialHealth:
        """Get credential health status for this specific user."""
        key = (user_id, credential_id)
        now = datetime.now(UTC)
        with self._lock:
            status = self._credential_status.get(key, CredentialHealth.HEALTHY)
            if status in (
                CredentialHealth.COOLDOWN,
                CredentialHealth.QUOTA_EXHAUSTED,
                CredentialHealth.INVALID_KEY,
                CredentialHealth.CONFIG_ERROR,
            ):
                expiry = self._credential_cooldowns.get(key)
                if expiry and now >= expiry:
                    self._credential_cooldowns.pop(key, None)
                    self._credential_status[key] = CredentialHealth.HEALTHY
                    return CredentialHealth.HEALTHY
            return status

    def is_credential_healthy(self, user_id: str, credential_id: str) -> bool:
        """Check if credential is fully healthy (not in error or cooldown) for this user."""
        return self.get_credential_health(user_id, credential_id) == CredentialHealth.HEALTHY

    def get_active_state_snapshot(self, user_id: str) -> tuple[set[Any], set[str]]:
        """Return (active_model_cooldowns, unhealthy_credentials) snapshot for this user safely under lock."""
        now = datetime.now(UTC)
        user_cooldowns: set[Any] = set()
        unhealthy_creds: set[str] = set()
        with self._lock:
            for (uid, cred_id, model_id), expiry in list(self._model_cooldowns.items()):
                if uid == user_id:
                    if now < expiry:
                        user_cooldowns.add((cred_id, model_id))
                    else:
                        self._model_cooldowns.pop((uid, cred_id, model_id), None)

            for (uid, cred_id), status in list(self._credential_status.items()):
                if uid == user_id:
                    expiry = self._credential_cooldowns.get((uid, cred_id))
                    if expiry and now >= expiry:
                        self._credential_cooldowns.pop((uid, cred_id), None)
                        self._credential_status[(uid, cred_id)] = CredentialHealth.HEALTHY
                        continue
                    if status != CredentialHealth.HEALTHY:
                        unhealthy_creds.add(cred_id)
        return user_cooldowns, unhealthy_creds

    def get_user_cooldowns(self, user_id: str) -> list[tuple[str, str, float]]:
        """Return list of (credential_id, model_id, seconds_remaining) for active cooldowns of this user."""
        now = datetime.now(UTC)
        results = []
        with self._lock:
            for (uid, cred_id, model_id), expiry in list(self._model_cooldowns.items()):
                if uid == user_id:
                    if now < expiry:
                        results.append((cred_id, model_id, (expiry - now).total_seconds()))
                    else:
                        self._model_cooldowns.pop((uid, cred_id, model_id), None)
        return results

    def get_user_credential_statuses(self, user_id: str) -> dict[str, CredentialHealth]:
        """Return dict of {credential_id: CredentialHealth} for this user."""
        now = datetime.now(UTC)
        results = {}
        with self._lock:
            for (uid, cred_id), status in list(self._credential_status.items()):
                if uid == user_id:
                    if status in (
                        CredentialHealth.COOLDOWN,
                        CredentialHealth.QUOTA_EXHAUSTED,
                        CredentialHealth.INVALID_KEY,
                        CredentialHealth.CONFIG_ERROR,
                    ):
                        expiry = self._credential_cooldowns.get((uid, cred_id))
                        if expiry and now >= expiry:
                            self._credential_cooldowns.pop((uid, cred_id), None)
                            self._credential_status[(uid, cred_id)] = CredentialHealth.HEALTHY
                            results[cred_id] = CredentialHealth.HEALTHY
                            continue
                    results[cred_id] = status
        return results

    def reset_user(self, user_id: str) -> None:
        """Clear all health states for a specific user."""
        with self._lock:
            for m_key in list(self._model_cooldowns.keys()):
                if m_key[0] == user_id:
                    self._model_cooldowns.pop(m_key, None)
            for s_key in list(self._credential_status.keys()):
                if s_key[0] == user_id:
                    self._credential_status.pop(s_key, None)
            for c_key in list(self._credential_cooldowns.keys()):
                if c_key[0] == user_id:
                    self._credential_cooldowns.pop(c_key, None)

    def reset(self) -> None:
        """Clear all health states (primarily for testing)."""
        with self._lock:
            self._model_cooldowns.clear()
            self._credential_status.clear()
            self._credential_cooldowns.clear()


def _compute_cooldown_seconds(classified_err: AIProviderError) -> float:
    """Tune cooldown duration by domain error class and HTTP status."""
    status_code = getattr(classified_err, "status_code", None)
    msg_lower = str(classified_err).lower()
    if status_code == 404 or "not found" in msg_lower or "no longer available" in msg_lower:
        return 3600.0
    if status_code == 403:
        return 600.0
    if isinstance(classified_err, AIRateLimitError):
        if getattr(classified_err, "is_project_quota_exhausted", False):
            return 600.0
        ra = getattr(classified_err, "retry_after", None)
        if ra is not None:
            return max(30.0, min(float(ra), 120.0))
        return 60.0
    if isinstance(classified_err, (AIServiceUnavailableError, AITimeoutError)) or status_code in (503, 504):
        return 120.0
    return 60.0


class AIOrchestrator:
    """Central AI Orchestration layer coordinating all model invocations, fallbacks, and health."""

    def __init__(
        self,
        router: AIRouter | None = None,
        health_registry: HealthRegistry | None = None,
        register_defaults: bool = True,
    ):
        self.router = router or AIRouter()
        self.health_registry = health_registry or HealthRegistry()
        self._adapters: dict[ProviderType, BaseProviderAdapter] = {}

        if register_defaults:
            self.register_adapter(GeminiAdapter())
            self.register_adapter(OpenRouterAdapter())
            self.register_adapter(GroqAdapter())

    def register_adapter(self, adapter: BaseProviderAdapter) -> None:
        """Register a provider adapter."""
        self._adapters[adapter.provider_type] = adapter

    def get_adapter(self, provider_type: ProviderType) -> BaseProviderAdapter | None:
        """Retrieve a registered provider adapter."""
        return self._adapters.get(provider_type)

    def _safe_record_telemetry(
        self,
        user_id: str,
        task: Any,
        candidate_provider: str,
        candidate_model: str,
        candidate_credential_id: str,
        success: bool,
        latency_ms: float,
        hops: list[dict[str, Any]],
        cost_tier: str = "FREE",
        failure_category: str | None = None,
        operation_id: str | None = None,
        preferred_credential_id: str | None = None,
        preferred_route_skipped: bool = False,
        preferred_route_skip_reason: str | None = None,
        fallback_level_override: int | None = None,
        skip_telemetry: bool = False,
        ttft_ms: float | None = None,
        prompt_mode: str | None = None,
    ) -> None:
        """Safely persist execution telemetry without leaking secrets or failing caller."""
        if skip_telemetry:
            return
        try:
            import uuid

            from app.db.repositories.ai_telemetry_repo import ai_telemetry_repo

            hops_count = len(hops)
            if fallback_level_override is not None:
                fallback_level = fallback_level_override
            else:
                fallback_level = 0
                if hops_count > 1:
                    providers_in_hops = {h.get("provider") for h in hops if h.get("provider")}
                    creds_in_hops = {h.get("credential_id") for h in hops if h.get("credential_id")}
                    if len(providers_in_hops) > 1:
                        fallback_level = 3
                    elif len(creds_in_hops) > 1:
                        fallback_level = 2
                    else:
                        fallback_level = 1

            task_val = task.value if hasattr(task, "value") else str(task)
            exec_id = f"exec_{uuid.uuid4().hex[:12]}"
            now_iso = datetime.now(UTC).isoformat()

            record_payload: dict[str, Any] = {
                "executionId": exec_id,
                "userId": user_id,
                "operationId": operation_id,
                "task": task_val,
                "providerUsed": candidate_provider,
                "modelUsed": candidate_model,
                "credentialIdUsed": candidate_credential_id,
                "success": success,
                "latencyMs": round(latency_ms, 2),
                "totalMs": round(latency_ms, 2),
                "fallbackLevel": fallback_level,
                "hopsCount": hops_count,
                "failureCategory": failure_category,
                "costTier": cost_tier,
                "preferenceConfigured": preferred_credential_id is not None,
                "preferredCredentialId": preferred_credential_id,
                "preferredRouteSkipped": preferred_route_skipped,
                "preferredRouteSkipReason": preferred_route_skip_reason,
                "attemptedHops": hops,
                "timestamp": now_iso,
            }
            if ttft_ms is not None:
                record_payload["ttftMs"] = round(ttft_ms, 2)
            if prompt_mode is not None:
                record_payload["promptMode"] = prompt_mode

            ai_telemetry_repo.record_execution(
                user_id=user_id,
                record=record_payload,
            )
        except Exception as err:
            logger.warning(f"Could not record AI execution telemetry for user {user_id}: {err}")

    async def execute_task(
        self,
        request: ExecutionRequest,
        profile: UserAIProfile | None = None,
        explicit_model_chain: list[str] | None = None,
        custom_adapter: BaseProviderAdapter | None = None,
        **kwargs,
    ) -> ExecutionResponse:
        """Alias for execute() to provide direct task execution interface."""
        return await self.execute(
            request=request,
            profile=profile,
            explicit_model_chain=explicit_model_chain,
            custom_adapter=custom_adapter,
            **kwargs,
        )

    async def execute(
        self,
        request: ExecutionRequest,
        profile: UserAIProfile | None = None,
        explicit_model_chain: list[str] | None = None,
        custom_adapter: BaseProviderAdapter | None = None,
        **kwargs,
    ) -> ExecutionResponse:
        """Execute an AI generation request with unified Level 1, 2, and 3 Fallback."""
        start_time = time.time()
        attempted_models: list[str] = []
        attempted_hops: list[dict[str, Any]] = list(request.prior_hops or [])
        last_error: AIProviderError | None = None

        # Snapshot active model cooldowns and unhealthy credentials safely under lock
        user_cooldowns, unhealthy_creds = self.health_registry.get_active_state_snapshot(
            request.user_id
        )

        # Resolve user profile from persistence if not explicitly provided
        user_profile = profile
        if user_profile is None and not explicit_model_chain:
            try:
                from app.services.ai_settings_service import ai_settings_service

                user_profile = await ai_settings_service.load_user_ai_profile(request.user_id)
            except Exception as e:
                logger.debug(f"Could not load persisted user AI profile for {request.user_id}: {e}")
                user_profile = None

        # Resolve candidate execution routes
        candidates = self.router.resolve_candidates(
            request=request,
            profile=user_profile,
            explicit_model_chain=explicit_model_chain,
            explicit_adapter=custom_adapter,
            registered_adapters=self._adapters,
            active_cooldowns=user_cooldowns,
            unhealthy_credentials=unhealthy_creds,
        )

        if not candidates:
            raise AIProviderUnavailableError(
                f"No healthy candidates available to service task {request.task.value} under active cost policy.",
                details={"task": request.task.value, "user_id": request.user_id},
            )

        # Resolve preferred credential for task (for observability and skip-reason tracking)
        task_key = request.task.value if hasattr(request.task, "value") else str(request.task)
        from app.ai.hub.task_key_normalizer import get_task_aliases

        aliases = get_task_aliases(request.task) or [task_key, str(request.task)]

        preferred_cred_id: str | None = None
        if user_profile and user_profile.task_routing:
            for k in aliases:
                if k in user_profile.task_routing:
                    preferred_cred_id = user_profile.task_routing[k]
                    break

        # Set of credentials pruned during this execution run (e.g. invalid key)
        pruned_credentials: set[str] = set()
        # Set of scope_ids with confirmed quota exhaustion
        exhausted_scope_ids: set[str] = set()

        for cand_idx, candidate in enumerate(candidates):
            # Skip if this candidate uses a credential pruned during this execution
            if candidate.credential_id in pruned_credentials:
                continue

            # Skip if this exact (cred_id, model_id) entered cooldown during this turn or for dynamic routing
            if not explicit_model_chain and self.health_registry.is_model_in_cooldown(
                request.user_id, candidate.credential_id, candidate.model_id
            ):
                continue

            # Level 2 check: if candidate shares a verified/known scope with an exhausted project, skip
            if candidate.project_scope and candidate.project_scope.scope_id in exhausted_scope_ids:
                if (
                    candidate.project_scope.verified
                    or candidate.project_scope.scope_type.value == "USER_DECLARED_PROJECT"
                ):
                    logger.info(
                        f"[QUOTA_SCOPE_SKIP] Skipping credential {candidate.credential_id} sharing exhausted scope {candidate.project_scope.scope_id}"
                    )
                    continue

            attempted_models.append(candidate.model_id)
            hop_start = time.time()
            per_hop_timeout = get_task_hop_timeout(request.task, request.execution_timeout)

            try:
                # Merge candidate api_key and thinking config if provided
                call_kwargs = dict(kwargs)
                if candidate.api_key and "api_key" not in call_kwargs:
                    call_kwargs["api_key"] = candidate.api_key
                effective_budget = request.thinking_budget
                effective_level = request.thinking_level
                if (
                    effective_budget is None
                    and effective_level is None
                    and request.task == AITaskType.ASSISTANT_CHAT
                    and candidate.provider == ProviderType.GEMINI
                ):
                    # Minimal/zero thinking default for low-latency conversational chat
                    effective_budget = 0
                if effective_budget is not None and "thinking_budget" not in call_kwargs:
                    call_kwargs["thinking_budget"] = effective_budget
                if effective_level is not None and "thinking_level" not in call_kwargs:
                    call_kwargs["thinking_level"] = effective_level

                if request.schema_cls is not None:
                    # Structured generation path with 1-shot self-repair
                    raw_text, structured_data = await self._execute_structured_with_repair(
                        candidate=candidate,
                        request=request,
                        per_hop_timeout=per_hop_timeout,
                        **call_kwargs,
                    )
                else:
                    # Plain text generation path
                    raw_text = await candidate.adapter.generate_text(
                        model=candidate.model_id,
                        prompt=request.prompt,
                        system_instruction=request.system_instruction,
                        temperature=request.temperature,
                        timeout=per_hop_timeout,
                        **call_kwargs,
                    )
                    structured_data = None

                hop_latency = (time.time() - hop_start) * 1000
                total_latency = (time.time() - start_time) * 1000

                attempted_hops.append(
                    {
                        "provider": candidate.provider.value,
                        "model": candidate.model_id,
                        "credential_id": candidate.credential_id,
                        "status": "SUCCESS",
                        "latency_ms": hop_latency,
                    }
                )

                logger.info(
                    f"[AI_SUCCESS] Completed request using {candidate.provider.value}:{candidate.model_id} via {candidate.credential_id}"
                )

                pref_skipped = False
                pref_skip_reason = None
                if preferred_cred_id and candidate.credential_id != preferred_cred_id:
                    pref_skipped = True
                    if preferred_cred_id in unhealthy_creds:
                        pref_skip_reason = "UNHEALTHY"
                    elif any(h.get("credential_id") == preferred_cred_id for h in attempted_hops):
                        pref_skip_reason = "RATE_LIMITED_OR_FAILED"
                    elif (request.user_id, preferred_cred_id) in user_cooldowns:
                        pref_skip_reason = "COOLDOWN"
                    else:
                        pref_skip_reason = "FALLBACK_TO_SIBLING"

                self._safe_record_telemetry(
                    user_id=request.user_id,
                    task=request.task,
                    candidate_provider=candidate.provider.value,
                    candidate_model=candidate.model_id,
                    candidate_credential_id=candidate.credential_id,
                    success=True,
                    latency_ms=total_latency,
                    hops=attempted_hops,
                    cost_tier=candidate.cost_tier.value
                    if hasattr(candidate.cost_tier, "value")
                    else str(candidate.cost_tier),
                    failure_category=None,
                    operation_id=request.operation_id,
                    preferred_credential_id=preferred_cred_id,
                    preferred_route_skipped=pref_skipped,
                    preferred_route_skip_reason=pref_skip_reason,
                    fallback_level_override=request.fallback_level_override,
                    skip_telemetry=request.skip_telemetry,
                )

                return ExecutionResponse(
                    text=raw_text,
                    structured_data=structured_data,
                    provider_used=candidate.provider,
                    model_used=candidate.model_id,
                    credential_id_used=candidate.credential_id,
                    latency_ms=total_latency,
                    attempted_hops=attempted_hops,
                )

            except Exception as raw_e:
                # If schema validation self-repair was exhausted and failed, abort immediately
                if isinstance(raw_e, AIOutputValidationError):
                    logger.error(
                        f"[AI_ERROR] Schema self-repair failed on {candidate.model_id}: {raw_e.message}. Aborting without fallback."
                    )
                    total_latency = (time.time() - start_time) * 1000
                    self._safe_record_telemetry(
                        user_id=request.user_id,
                        task=request.task,
                        candidate_provider=candidate.provider.value,
                        candidate_model=candidate.model_id,
                        candidate_credential_id=candidate.credential_id,
                        success=False,
                        latency_ms=total_latency,
                        hops=attempted_hops,
                        cost_tier=candidate.cost_tier.value
                        if hasattr(candidate.cost_tier, "value")
                        else str(candidate.cost_tier),
                        failure_category="AIOutputValidationError",
                        operation_id=request.operation_id,
                        preferred_credential_id=preferred_cred_id,
                        preferred_route_skipped=bool(preferred_cred_id and candidate.credential_id != preferred_cred_id),
                        preferred_route_skip_reason="SCHEMA_VALIDATION_ERROR",
                        fallback_level_override=request.fallback_level_override,
                        skip_telemetry=request.skip_telemetry,
                    )
                    raise raw_e

                hop_latency = (time.time() - hop_start) * 1000
                classified_err = candidate.adapter.classify_error(raw_e, candidate.model_id)
                last_error = classified_err

                candidate_secrets = [candidate.api_key] if candidate.api_key else None
                safe_err_str = sanitize_text(str(classified_err), candidate_secrets)
                safe_err_msg = sanitize_text(classified_err.message, candidate_secrets)

                attempted_hops.append(
                    {
                        "provider": candidate.provider.value,
                        "model": candidate.model_id,
                        "credential_id": candidate.credential_id,
                        "status": "FAILED",
                        "error": safe_err_str,
                        "latency_ms": hop_latency,
                    }
                )

                # Fatal non-transient error: Safety policy refusal aborts immediately without hopping
                if isinstance(classified_err, AISafetyError):
                    logger.error(
                        f"[AI_ERROR] Safety policy refusal on {candidate.model_id}: {safe_err_msg}. Aborting without fallback."
                    )
                    total_latency = (time.time() - start_time) * 1000
                    self._safe_record_telemetry(
                        user_id=request.user_id,
                        task=request.task,
                        candidate_provider=candidate.provider.value,
                        candidate_model=candidate.model_id,
                        candidate_credential_id=candidate.credential_id,
                        success=False,
                        latency_ms=total_latency,
                        hops=attempted_hops,
                        cost_tier=candidate.cost_tier.value
                        if hasattr(candidate.cost_tier, "value")
                        else str(candidate.cost_tier),
                        failure_category="AISafetyError",
                        operation_id=request.operation_id,
                        preferred_credential_id=preferred_cred_id,
                        preferred_route_skipped=bool(preferred_cred_id and candidate.credential_id != preferred_cred_id),
                        preferred_route_skip_reason="SAFETY_REFUSAL",
                        fallback_level_override=request.fallback_level_override,
                        skip_telemetry=request.skip_telemetry,
                    )
                    raise classified_err from raw_e

                # Granular auth/config handling (401 invalid key vs 403 model-specific denial)
                if isinstance(classified_err, (AIAuthenticationError, AIConfigurationError)):
                    err_code = getattr(classified_err, "status_code", None)
                    has_other_credential = any(
                        c.credential_id != candidate.credential_id and c.credential_id not in pruned_credentials
                        for c in candidates[cand_idx + 1 :]
                    )
                    has_other_model_on_same_cred = any(
                        c.credential_id == candidate.credential_id and c.model_id != candidate.model_id
                        for c in candidates[cand_idx + 1 :]
                    )

                    if err_code == 403:
                        # Model-specific 403 denial: bench ONLY this (user, cred, model), keep credential healthy for other models
                        self.health_registry.set_model_cooldown(
                            user_id=request.user_id,
                            credential_id=candidate.credential_id,
                            model_id=candidate.model_id,
                            duration_seconds=600.0,
                        )
                        if not request.abort_on_auth_error and (has_other_model_on_same_cred or has_other_credential):
                            logger.warning(
                                f"[AI_403_MODEL_COOLDOWN] Model {candidate.model_id} denied on {candidate.credential_id}. "
                                "Benching model only and failing over..."
                            )
                            continue
                    else:
                        # 401 invalid key: cooldown credential for 600s and prune for this request
                        self.health_registry.set_credential_health(
                            user_id=request.user_id,
                            credential_id=candidate.credential_id,
                            status=CredentialHealth.INVALID_KEY
                            if isinstance(classified_err, AIAuthenticationError)
                            else CredentialHealth.CONFIG_ERROR,
                            duration_seconds=600.0,
                        )
                        pruned_credentials.add(candidate.credential_id)
                        if not request.abort_on_auth_error and has_other_credential:
                            logger.warning(
                                f"[AI_401_CRED_FAILOVER] Auth/config error on {candidate.credential_id} ({candidate.model_id}). "
                                "Pruning credential and failing over to next credential..."
                            )
                            continue

                    logger.error(
                        f"[AI_ERROR] Fatal auth/config error on {candidate.credential_id} ({candidate.model_id}): {safe_err_msg}. Aborting without fallback."
                    )
                    total_latency = (time.time() - start_time) * 1000
                    self._safe_record_telemetry(
                        user_id=request.user_id,
                        task=request.task,
                        candidate_provider=candidate.provider.value,
                        candidate_model=candidate.model_id,
                        candidate_credential_id=candidate.credential_id,
                        success=False,
                        latency_ms=total_latency,
                        hops=attempted_hops,
                        cost_tier=candidate.cost_tier.value
                        if hasattr(candidate.cost_tier, "value")
                        else str(candidate.cost_tier),
                        failure_category=classified_err.__class__.__name__,
                        operation_id=request.operation_id,
                        preferred_credential_id=preferred_cred_id,
                        preferred_route_skipped=bool(preferred_cred_id and candidate.credential_id != preferred_cred_id),
                        preferred_route_skip_reason="INVALID_OR_UNCONFIGURED_KEY",
                        fallback_level_override=request.fallback_level_override,
                        skip_telemetry=request.skip_telemetry,
                    )
                    raise classified_err from raw_e

                # Tuned error-class cooldowns (503/504=120s, 429 RPM=30-120s, 429 project=600s, 404=3600s)
                retry_duration = _compute_cooldown_seconds(classified_err)
                self.health_registry.set_model_cooldown(
                    user_id=request.user_id,
                    credential_id=candidate.credential_id,
                    model_id=candidate.model_id,
                    duration_seconds=retry_duration,
                )

                # ONLY prune the entire project scope if project quota exhaustion is confirmed by structured classifier!
                # Transient per-minute rate limits must NOT poison the project scope, allowing adjacent models to be attempted.
                if getattr(classified_err, "is_project_quota_exhausted", False):
                    if candidate.project_scope and (
                        candidate.project_scope.verified
                        or candidate.project_scope.scope_type.value == "USER_DECLARED_PROJECT"
                    ):
                        exhausted_scope_ids.add(candidate.project_scope.scope_id)
                        logger.warning(
                            f"[QUOTA_SCOPE_EXHAUSTED] Confirmed project quota exhausted for scope {candidate.project_scope.scope_id}. Pruning scope."
                        )

                logger.warning(
                    f"[AI_INSTANT_FALLBACK] {candidate.provider.value}:{candidate.model_id} on {candidate.credential_id} encountered {classified_err.__class__.__name__} "
                    f"({safe_err_msg}). Seamlessly trying next candidate..."
                )
                continue

        # If all candidates fail
        total_latency = (time.time() - start_time) * 1000
        last_hop = attempted_hops[-1] if attempted_hops else {}
        self._safe_record_telemetry(
            user_id=request.user_id,
            task=request.task,
            candidate_provider=str(last_hop.get("provider", "UNKNOWN")),
            candidate_model=str(last_hop.get("model", "UNKNOWN")),
            candidate_credential_id=str(last_hop.get("credential_id", "UNKNOWN")),
            success=False,
            latency_ms=total_latency,
            hops=attempted_hops,
            cost_tier="FREE",
            failure_category=last_error.__class__.__name__
            if last_error
            else "AIProviderUnavailableError",
            operation_id=request.operation_id,
            preferred_credential_id=preferred_cred_id,
            preferred_route_skipped=bool(preferred_cred_id),
            preferred_route_skip_reason="ALL_CANDIDATES_FAILED",
            fallback_level_override=request.fallback_level_override,
            skip_telemetry=request.skip_telemetry,
        )
        safe_last_err = sanitize_text(str(last_error))
        raise AIProviderUnavailableError(
            f"All models in fallback chain ({', '.join(attempted_models)}) failed. Last error: {safe_last_err}",
            details={"attempted_models": attempted_models, "last_error": safe_last_err},
        )

    async def execute_stream(
        self,
        request: ExecutionRequest,
        profile: UserAIProfile | None = None,
        explicit_model_chain: list[str] | None = None,
        custom_adapter: BaseProviderAdapter | None = None,
        **kwargs,
    ) -> AsyncIterator[dict[str, Any]]:
        """Stream an AI text generation request with pre-first-token failover.

        Yields event dicts:
          - {"type": "status", "phase": "routing"|"switching_backup", "label": ..., "provider": ..., "model": ...}
          - {"type": "token", "delta": "..."}
          - {"type": "complete", "response": ExecutionResponse, "ttft_ms": float|None, "total_ms": float}
          - {"type": "midstream_error", "code": str, "message": str, "attempted_hops": list}

        Failover invariant: once ANY token has been yielded to the caller, never
        silently concatenate a second model's output; terminate with midstream_error.
        """
        start_time = time.time()
        attempted_models: list[str] = []
        attempted_hops: list[dict[str, Any]] = list(request.prior_hops or [])
        last_error: AIProviderError | None = None
        prompt_mode = (request.metadata or {}).get("prompt_mode")

        user_cooldowns, unhealthy_creds = self.health_registry.get_active_state_snapshot(
            request.user_id
        )

        user_profile = profile
        if user_profile is None and not explicit_model_chain:
            try:
                from app.services.ai_settings_service import ai_settings_service

                user_profile = await ai_settings_service.load_user_ai_profile(request.user_id)
            except Exception as e:
                logger.debug(f"Could not load persisted user AI profile for {request.user_id}: {e}")
                user_profile = None

        candidates = self.router.resolve_candidates(
            request=request,
            profile=user_profile,
            explicit_model_chain=explicit_model_chain,
            explicit_adapter=custom_adapter,
            registered_adapters=self._adapters,
            active_cooldowns=user_cooldowns,
            unhealthy_credentials=unhealthy_creds,
        )

        if not candidates:
            raise AIProviderUnavailableError(
                f"No healthy candidates available to service task {request.task.value} under active cost policy.",
                details={"task": request.task.value, "user_id": request.user_id},
            )

        task_key = request.task.value if hasattr(request.task, "value") else str(request.task)
        from app.ai.hub.task_key_normalizer import get_task_aliases

        aliases = get_task_aliases(request.task) or [task_key, str(request.task)]

        preferred_cred_id: str | None = None
        if user_profile and user_profile.task_routing:
            for k in aliases:
                if k in user_profile.task_routing:
                    preferred_cred_id = user_profile.task_routing[k]
                    break

        pruned_credentials: set[str] = set()
        exhausted_scope_ids: set[str] = set()
        had_attempt_failure = bool(request.prior_hops)

        for cand_idx, candidate in enumerate(candidates):
            if candidate.credential_id in pruned_credentials:
                continue

            if not explicit_model_chain and self.health_registry.is_model_in_cooldown(
                request.user_id, candidate.credential_id, candidate.model_id
            ):
                continue

            if candidate.project_scope and candidate.project_scope.scope_id in exhausted_scope_ids:
                if (
                    candidate.project_scope.verified
                    or candidate.project_scope.scope_type.value == "USER_DECLARED_PROJECT"
                ):
                    continue

            attempted_models.append(candidate.model_id)
            hop_start = time.time()
            per_hop_timeout = get_task_hop_timeout(request.task, request.execution_timeout)

            phase = "switching_backup" if had_attempt_failure else "routing"
            label = (
                f"Switching to backup ({candidate.model_id})..."
                if had_attempt_failure
                else f"Routing to {candidate.model_id}..."
            )
            yield {
                "type": "status",
                "phase": phase,
                "label": label,
                "provider": candidate.provider.value,
                "model": candidate.model_id,
            }

            call_kwargs = dict(kwargs)
            if candidate.api_key and "api_key" not in call_kwargs:
                call_kwargs["api_key"] = candidate.api_key
            effective_budget = request.thinking_budget
            effective_level = request.thinking_level
            if (
                effective_budget is None
                and effective_level is None
                and request.task == AITaskType.ASSISTANT_CHAT
                and candidate.provider == ProviderType.GEMINI
            ):
                effective_budget = 0
            if effective_budget is not None and "thinking_budget" not in call_kwargs:
                call_kwargs["thinking_budget"] = effective_budget
            if effective_level is not None and "thinking_level" not in call_kwargs:
                call_kwargs["thinking_level"] = effective_level

            chunks: list[str] = []
            emitted_any = False
            ttft_ms: float | None = None

            try:
                async for delta in candidate.adapter.generate_text_stream(
                    model=candidate.model_id,
                    prompt=request.prompt,
                    system_instruction=request.system_instruction,
                    temperature=request.temperature,
                    timeout=per_hop_timeout,
                    **call_kwargs,
                ):
                    if not delta:
                        continue
                    if not emitted_any:
                        emitted_any = True
                        ttft_ms = (time.time() - start_time) * 1000
                    chunks.append(delta)
                    yield {"type": "token", "delta": delta}

                full_text = "".join(chunks)
                hop_latency = (time.time() - hop_start) * 1000
                total_latency = (time.time() - start_time) * 1000

                attempted_hops.append(
                    {
                        "provider": candidate.provider.value,
                        "model": candidate.model_id,
                        "credential_id": candidate.credential_id,
                        "status": "SUCCESS",
                        "latency_ms": round(hop_latency, 2),
                    }
                )

                pref_skipped = False
                pref_skip_reason = None
                if preferred_cred_id and candidate.credential_id != preferred_cred_id:
                    pref_skipped = True
                    if preferred_cred_id in unhealthy_creds:
                        pref_skip_reason = "UNHEALTHY"
                    elif any(h.get("credential_id") == preferred_cred_id for h in attempted_hops):
                        pref_skip_reason = "RATE_LIMITED_OR_FAILED"
                    else:
                        pref_skip_reason = "FALLBACK_TO_SIBLING"

                self._safe_record_telemetry(
                    user_id=request.user_id,
                    task=request.task,
                    candidate_provider=candidate.provider.value,
                    candidate_model=candidate.model_id,
                    candidate_credential_id=candidate.credential_id,
                    success=True,
                    latency_ms=total_latency,
                    hops=attempted_hops,
                    cost_tier=candidate.cost_tier.value
                    if hasattr(candidate.cost_tier, "value")
                    else str(candidate.cost_tier),
                    failure_category=None,
                    operation_id=request.operation_id,
                    preferred_credential_id=preferred_cred_id,
                    preferred_route_skipped=pref_skipped,
                    preferred_route_skip_reason=pref_skip_reason,
                    fallback_level_override=request.fallback_level_override,
                    skip_telemetry=request.skip_telemetry,
                    ttft_ms=ttft_ms,
                    prompt_mode=prompt_mode,
                )

                yield {
                    "type": "complete",
                    "response": ExecutionResponse(
                        text=full_text,
                        structured_data=None,
                        provider_used=candidate.provider,
                        model_used=candidate.model_id,
                        credential_id_used=candidate.credential_id,
                        latency_ms=total_latency,
                        attempted_hops=attempted_hops,
                    ),
                    "ttft_ms": ttft_ms,
                    "total_ms": total_latency,
                }
                return

            except asyncio.CancelledError:
                raise

            except Exception as raw_e:
                hop_latency = (time.time() - hop_start) * 1000
                classified_err = candidate.adapter.classify_error(raw_e, candidate.model_id)
                last_error = classified_err
                had_attempt_failure = True

                candidate_secrets = [candidate.api_key] if candidate.api_key else None
                safe_err_str = sanitize_text(str(classified_err), candidate_secrets)
                safe_err_msg = sanitize_text(classified_err.message, candidate_secrets)

                attempted_hops.append(
                    {
                        "provider": candidate.provider.value,
                        "model": candidate.model_id,
                        "credential_id": candidate.credential_id,
                        "status": "FAILED",
                        "error": safe_err_str,
                        "latency_ms": round(hop_latency, 2),
                    }
                )

                # MID-STREAM ERROR: at least 1 token already left the wire.
                # NEVER silently concatenate another model's output.
                if emitted_any:
                    total_latency = (time.time() - start_time) * 1000
                    retry_duration = _compute_cooldown_seconds(classified_err)
                    self.health_registry.set_model_cooldown(
                        user_id=request.user_id,
                        credential_id=candidate.credential_id,
                        model_id=candidate.model_id,
                        duration_seconds=retry_duration,
                    )
                    self._safe_record_telemetry(
                        user_id=request.user_id,
                        task=request.task,
                        candidate_provider=candidate.provider.value,
                        candidate_model=candidate.model_id,
                        candidate_credential_id=candidate.credential_id,
                        success=False,
                        latency_ms=total_latency,
                        hops=attempted_hops,
                        cost_tier=candidate.cost_tier.value
                        if hasattr(candidate.cost_tier, "value")
                        else str(candidate.cost_tier),
                        failure_category=classified_err.__class__.__name__,
                        operation_id=request.operation_id,
                        preferred_credential_id=preferred_cred_id,
                        preferred_route_skipped=bool(preferred_cred_id and candidate.credential_id != preferred_cred_id),
                        preferred_route_skip_reason="MIDSTREAM_ERROR",
                        fallback_level_override=request.fallback_level_override,
                        skip_telemetry=request.skip_telemetry,
                        ttft_ms=ttft_ms,
                        prompt_mode=prompt_mode,
                    )
                    logger.warning(
                        f"[AI_MIDSTREAM_ERROR] {candidate.provider.value}:{candidate.model_id} failed after first token: {safe_err_msg}"
                    )
                    yield {
                        "type": "midstream_error",
                        "code": classified_err.__class__.__name__,
                        "message": "The response stream was interrupted. Please try again.",
                        "attempted_hops": attempted_hops,
                        "ttft_ms": ttft_ms,
                        "total_ms": total_latency,
                    }
                    return

                # Pre-first-token failures mirror execute() error & cooldown semantics
                if isinstance(classified_err, AISafetyError):
                    total_latency = (time.time() - start_time) * 1000
                    self._safe_record_telemetry(
                        user_id=request.user_id,
                        task=request.task,
                        candidate_provider=candidate.provider.value,
                        candidate_model=candidate.model_id,
                        candidate_credential_id=candidate.credential_id,
                        success=False,
                        latency_ms=total_latency,
                        hops=attempted_hops,
                        cost_tier=candidate.cost_tier.value
                        if hasattr(candidate.cost_tier, "value")
                        else str(candidate.cost_tier),
                        failure_category="AISafetyError",
                        operation_id=request.operation_id,
                        preferred_credential_id=preferred_cred_id,
                        preferred_route_skipped=bool(preferred_cred_id and candidate.credential_id != preferred_cred_id),
                        preferred_route_skip_reason="SAFETY_REFUSAL",
                        fallback_level_override=request.fallback_level_override,
                        skip_telemetry=request.skip_telemetry,
                        prompt_mode=prompt_mode,
                    )
                    raise classified_err from raw_e

                if isinstance(classified_err, (AIAuthenticationError, AIConfigurationError)):
                    err_code = getattr(classified_err, "status_code", None)
                    has_other_credential = any(
                        c.credential_id != candidate.credential_id and c.credential_id not in pruned_credentials
                        for c in candidates[cand_idx + 1 :]
                    )
                    has_other_model_on_same_cred = any(
                        c.credential_id == candidate.credential_id and c.model_id != candidate.model_id
                        for c in candidates[cand_idx + 1 :]
                    )

                    if err_code == 403:
                        self.health_registry.set_model_cooldown(
                            user_id=request.user_id,
                            credential_id=candidate.credential_id,
                            model_id=candidate.model_id,
                            duration_seconds=600.0,
                        )
                        if not request.abort_on_auth_error and (has_other_model_on_same_cred or has_other_credential):
                            continue
                    else:
                        self.health_registry.set_credential_health(
                            user_id=request.user_id,
                            credential_id=candidate.credential_id,
                            status=CredentialHealth.INVALID_KEY
                            if isinstance(classified_err, AIAuthenticationError)
                            else CredentialHealth.CONFIG_ERROR,
                            duration_seconds=600.0,
                        )
                        pruned_credentials.add(candidate.credential_id)
                        if not request.abort_on_auth_error and has_other_credential:
                            continue

                    total_latency = (time.time() - start_time) * 1000
                    self._safe_record_telemetry(
                        user_id=request.user_id,
                        task=request.task,
                        candidate_provider=candidate.provider.value,
                        candidate_model=candidate.model_id,
                        candidate_credential_id=candidate.credential_id,
                        success=False,
                        latency_ms=total_latency,
                        hops=attempted_hops,
                        cost_tier=candidate.cost_tier.value
                        if hasattr(candidate.cost_tier, "value")
                        else str(candidate.cost_tier),
                        failure_category=classified_err.__class__.__name__,
                        operation_id=request.operation_id,
                        preferred_credential_id=preferred_cred_id,
                        preferred_route_skipped=bool(preferred_cred_id and candidate.credential_id != preferred_cred_id),
                        preferred_route_skip_reason="INVALID_OR_UNCONFIGURED_KEY",
                        fallback_level_override=request.fallback_level_override,
                        skip_telemetry=request.skip_telemetry,
                        prompt_mode=prompt_mode,
                    )
                    raise classified_err from raw_e

                retry_duration = _compute_cooldown_seconds(classified_err)
                self.health_registry.set_model_cooldown(
                    user_id=request.user_id,
                    credential_id=candidate.credential_id,
                    model_id=candidate.model_id,
                    duration_seconds=retry_duration,
                )

                if getattr(classified_err, "is_project_quota_exhausted", False):
                    if candidate.project_scope and (
                        candidate.project_scope.verified
                        or candidate.project_scope.scope_type.value == "USER_DECLARED_PROJECT"
                    ):
                        exhausted_scope_ids.add(candidate.project_scope.scope_id)

                logger.warning(
                    f"[AI_STREAM_FALLBACK] {candidate.provider.value}:{candidate.model_id} on {candidate.credential_id} "
                    f"failed before first token ({classified_err.__class__.__name__}). Trying next candidate..."
                )
                continue

        total_latency = (time.time() - start_time) * 1000
        last_hop = attempted_hops[-1] if attempted_hops else {}
        self._safe_record_telemetry(
            user_id=request.user_id,
            task=request.task,
            candidate_provider=str(last_hop.get("provider", "UNKNOWN")),
            candidate_model=str(last_hop.get("model", "UNKNOWN")),
            candidate_credential_id=str(last_hop.get("credential_id", "UNKNOWN")),
            success=False,
            latency_ms=total_latency,
            hops=attempted_hops,
            cost_tier="FREE",
            failure_category=last_error.__class__.__name__ if last_error else "AIProviderUnavailableError",
            operation_id=request.operation_id,
            preferred_credential_id=preferred_cred_id,
            preferred_route_skipped=bool(preferred_cred_id),
            preferred_route_skip_reason="ALL_CANDIDATES_FAILED",
            fallback_level_override=request.fallback_level_override,
            skip_telemetry=request.skip_telemetry,
            prompt_mode=prompt_mode,
        )
        safe_last_err = sanitize_text(str(last_error))
        raise AIProviderUnavailableError(
            f"All models in fallback chain ({', '.join(attempted_models)}) failed. Last error: {safe_last_err}",
            details={"attempted_models": attempted_models, "last_error": safe_last_err},
        )

    async def _execute_structured_with_repair(
        self,
        candidate: CandidateRoute,
        request: ExecutionRequest,
        per_hop_timeout: float | None = None,
        **kwargs,
    ) -> tuple[str, Any]:
        """Execute structured JSON generation with guaranteed 1-shot self-repair on schema validation failure."""
        schema = request.schema_cls
        assert schema is not None
        effective_timeout = per_hop_timeout or request.execution_timeout

        try:
            return await candidate.adapter.generate_structured(
                model=candidate.model_id,
                prompt=request.prompt,
                schema=schema,
                system_instruction=request.system_instruction,
                temperature=request.temperature,
                timeout=effective_timeout,
                **kwargs,
            )
        except SchemaRepairNeededError as repair_err:
            logger.warning(
                f"[AI_SCHEMA_RETRY] Structured output validation failed on {candidate.model_id}: {repair_err.original_error}. "
                "Attempting 1-shot self-repair prompt..."
            )
            raw_output = repair_err.raw_output
            repair_prompt = (
                f"The following JSON failed schema validation:\n```json\n{raw_output}\n```\n"
                f"Validation Error: {repair_err.original_error}\n"
                f"Please correct the JSON so it strictly satisfies the requested schema."
            )
            try:
                # 1-shot repair invocation
                repaired_raw, repaired_obj = await candidate.adapter.generate_structured(
                    model=candidate.model_id,
                    prompt=repair_prompt,
                    schema=schema,
                    system_instruction=request.system_instruction,
                    temperature=request.temperature,
                    timeout=effective_timeout,
                    **kwargs,
                )
                return repaired_raw, repaired_obj
            except Exception as final_err:
                orig_err = getattr(final_err, "original_error", final_err)
                raise AIOutputValidationError(
                    f"Model {candidate.model_id} produced invalid structured output that failed Pydantic validation: {orig_err}",
                    model=candidate.model_id,
                    details={"raw_output": raw_output, "error": str(orig_err)},
                ) from final_err

    async def aclose(self) -> None:
        """Close pooled HTTP clients across all registered adapters."""
        for adapter in self._adapters.values():
            close_fn = getattr(adapter, "aclose", None)
            if callable(close_fn):
                await close_fn()

    async def execute_embedding(
        self,
        text: str,
        user_id: str = "system_default",
        provider: ProviderType = ProviderType.GEMINI,
        model: str | None = None,
        custom_adapter: BaseProviderAdapter | None = None,
        **kwargs,
    ) -> list[float]:
        """Execute vector embedding directly via target provider adapter (isolated from text fallback)."""
        adapter = custom_adapter or self._adapters.get(provider)
        if not adapter:
            raise AIProviderUnavailableError(f"No adapter registered for provider {provider.value}")
        return await adapter.embed(text=text, model=model, **kwargs)


# Module-level singleton instance
ai_orchestrator = AIOrchestrator()

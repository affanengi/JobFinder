"""Dedicated Gemini Assistant Credential Pool & Deterministic Hierarchical Fallback Engine.

Follows the mandatory sequence:
Dedicated Key 1 -> Configured Model Fallbacks on Key 1
-> Dedicated Key 2 -> Configured Model Fallbacks on Key 2
-> Optional Dedicated Key 3 -> Configured Model Fallbacks on Key 3
-> Existing JobFinder Task Routing Map (AIHubOrchestrator)

Security Invariants:
- Dedicated assistant keys are isolated from the existing Task Routing Map.
- Zero key logging or exposure in telemetry, error payloads, or client responses.
- Malformed request / validation errors (HTTP 400) abort immediately without cycling keys.
- Authentication failures (HTTP 401/403) trigger key invalidation and advance to next key.
- Quota exhaustion (HTTP 429) advances models, and advances to next key when key quota exhausted.
- Overall 45.0-second turn deadline is strictly enforced.
"""

import asyncio
from collections.abc import AsyncIterator, Awaitable
import logging
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Callable, Optional

import anyio

from google.genai import types

from app.ai.adapters.gemini_adapter import (
    GeminiAdapter,
    build_thinking_config,
    get_pooled_gemini_client,
)
from app.ai.errors import (
    AIAuthenticationError,
    AIOutputValidationError,
    AIProviderUnavailableError,
    AIRateLimitError,
    AIRequestError,
    AIServiceUnavailableError,
    AITimeoutError,
    AITransientError,
)
from app.ai.hub.models import ExecutionRequest
from app.ai.hub.orchestrator import AIOrchestrator, ai_orchestrator
from app.ai.hub.types import AITaskType, CredentialHealth, ProviderType
from app.core.config import settings

logger = logging.getLogger("jobFinder.ai.assistant_fallback")

# Wave 1 B.5: Keep hedging DISABLED until live Wave 1 latencies are measured (hedging doubles free-tier RPM)
ASSISTANT_HEDGE_DELAY_SECONDS: float = 0.0

# Wave 1 B.7: Fast Flash Lite tier tried first across all keys; standard Flash models only as last resort
FAST_ASSISTANT_MODEL_CHAIN: list[str] = [
    "gemini-3.5-flash-lite",  # Verified 1.8s (default) / accepts thinking_level=MINIMAL
    "gemini-3.1-flash-lite",  # Verified 1.1s (thinking_budget=0)
]

STANDARD_ASSISTANT_FLASH_CHAIN: list[str] = [
    "gemini-3.5-flash",
    "gemini-3.6-flash",
    "gemini-3.7-flash",
    "gemini-3.8-flash",
]

# Supported Gemini Model Priority Chain for Assistant Chat (Fast Lite first, standard Flash last)
DEFAULT_ASSISTANT_MODEL_CHAIN: list[str] = FAST_ASSISTANT_MODEL_CHAIN + STANDARD_ASSISTANT_FLASH_CHAIN

ASSISTANT_PER_HOP_TIMEOUT_SECONDS: float = 8.0
ASSISTANT_DEFAULT_TURN_DEADLINE_SECONDS: float = 25.0


@dataclass
class AssistantExecutionResult:
    """Telemetry and output from an assistant execution turn."""

    text: str
    model_used: str
    provider_used: str
    credential_tier: str  # e.g. "dedicated_key_1", "dedicated_key_2", "task_routing_map"
    credential_id_used: str
    attempted_hops: list[dict[str, Any]] = field(default_factory=list)
    latency_ms: float = 0.0
    fallback_level: int = 0  # 0=primary, 1=model fallback, 2=key fallback, 3=task routing map fallback


class AssistantFallbackEngine:
    """Manages dedicated Gemini assistant credentials, hierarchical fallbacks, and safe telemetry."""

    def __init__(self, key_cooldown_seconds: float = 300.0):
        self.key_cooldown_seconds = key_cooldown_seconds
        # In-memory tracking of bad or exhausted dedicated keys: key_name -> cooldown_until datetime
        self._key_cooldowns: dict[str, datetime] = {}
        self._gemini_adapter = GeminiAdapter(fallback_to_default_key=False)

    def get_configured_dedicated_keys(self) -> list[tuple[str, str]]:
        """Return list of (key_name, api_key_value) for all non-empty configured dedicated keys.

        Order is strictly preserved: Key 1, then Key 2, then Key 3.
        """
        pool: list[tuple[str, str]] = []
        if settings.GEMINI_ASSISTANT_API_KEY_1 and settings.GEMINI_ASSISTANT_API_KEY_1.strip():
            pool.append(("gemini_assistant_key_1", settings.GEMINI_ASSISTANT_API_KEY_1.strip()))
        if settings.GEMINI_ASSISTANT_API_KEY_2 and settings.GEMINI_ASSISTANT_API_KEY_2.strip():
            pool.append(("gemini_assistant_key_2", settings.GEMINI_ASSISTANT_API_KEY_2.strip()))
        if settings.GEMINI_ASSISTANT_API_KEY_3 and settings.GEMINI_ASSISTANT_API_KEY_3.strip():
            pool.append(("gemini_assistant_key_3", settings.GEMINI_ASSISTANT_API_KEY_3.strip()))
        return pool

    def is_key_in_cooldown(self, key_name: str) -> bool:
        """Check if a dedicated key is temporarily in cooldown."""
        expiry = self._key_cooldowns.get(key_name)
        if not expiry:
            return False
        if datetime.now(UTC) < expiry:
            return True
        self._key_cooldowns.pop(key_name, None)
        return False

    def mark_key_cooldown(self, key_name: str, duration_seconds: Optional[float] = None) -> None:
        """Place a dedicated key into cooldown (e.g. invalid key or project quota exhaustion)."""
        dur = duration_seconds if duration_seconds is not None else self.key_cooldown_seconds
        self._key_cooldowns[key_name] = datetime.now(UTC) + timedelta(seconds=dur)
        logger.warning(f"[ASSISTANT_FALLBACK] Dedicated key '{key_name}' marked in cooldown for {dur}s")

    def reset_cooldowns(self) -> None:
        """Clear all dedicated key cooldowns and shared singleton HealthRegistry (primarily for testing)."""
        self._key_cooldowns.clear()
        ai_orchestrator.health_registry.reset()

    def _safe_load_user_ai_context(
        self, user_id: str
    ) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        """Load user AI settings and credentials metadata safely (returns empty on error)."""
        if not user_id:
            return {}, []
        try:
            from app.db.repositories.ai_credential_repo import ai_credential_repo
            settings_data = ai_credential_repo.get_settings(user_id) or {}
            creds_raw = ai_credential_repo.list_credentials(user_id) or []
            return settings_data, creds_raw
        except Exception as e:
            logger.warning(f"[ASSISTANT_PRIORITY] Could not load user AI settings/creds: {e}")
            return {}, []

    def _build_user_credentials(
        self, user_id: str, creds_raw: list[dict[str, Any]], only_ids: set[str] | None = None, providers: set[str] | None = None
    ) -> list[Any]:
        """Build UserCredential objects decrypting only the targeted credentials."""
        from app.ai.hub.crypto import decrypt_api_key
        from app.ai.hub.models import ProjectScope, UserCredential
        from app.ai.hub.types import CredentialTier, ScopeType

        user_creds = []
        for c in creds_raw:
            if not c.get("enabled", True):
                continue
            cid = c.get("credentialId", "")
            prov = str(c.get("provider", "gemini")).lower()
            if only_ids is not None and cid not in only_ids:
                continue
            if providers is not None and prov not in providers:
                continue
            dec_key = None
            if c.get("encryptedApiKey"):
                try:
                    dec_key = decrypt_api_key(c["encryptedApiKey"])
                except Exception:
                    continue
            scope_raw = c.get("projectScope") or {}
            ps = ProjectScope(
                scope_id=scope_raw.get("scope_id", "default_scope"),
                scope_type=ScopeType(
                    scope_raw.get("scope_type", ScopeType.UNVERIFIED_UNIQUE.value)
                ),
                verified=scope_raw.get("verified", False),
            )
            user_creds.append(
                UserCredential(
                    id=cid,
                    user_id=user_id,
                    provider=ProviderType(prov),
                    friendly_name=c.get("friendlyName", ""),
                    encrypted_api_key=c.get("encryptedApiKey", ""),
                    masked_key=c.get("maskedApiKey", ""),
                    decrypted_key=dec_key,
                    cost_tier=CredentialTier(c.get("costTier", CredentialTier.FREE_TIER.value)),
                    project_scope=ps,
                    is_active=True,
                    health_status=CredentialHealth.HEALTHY,
                )
            )
        return user_creds

    async def _attempt_user_priority_routes(
        self,
        user_id: str,
        prompt: str,
        system_instruction: str,
        turn_start_time: float,
        deadline_time: float,
        override_orchestrator: Optional[AIOrchestrator] = None,
        operation_id: Optional[str] = None,
        temperature: float = 0.7,
        settings_data: Optional[dict[str, Any]] = None,
        creds_raw: Optional[list[dict[str, Any]]] = None,
        prior_hops: Optional[list[dict[str, Any]]] = None,
        explicit_models: Optional[list[str]] = None,
    ) -> dict[str, Any]:
        """Attempt execution via user-configured 3-tier JobFinder AI priority connections.

        Uses the persistent ai_orchestrator singleton so HealthRegistry cooldowns persist across turns.
        Single telemetry write: orchestrator emits the single accurate record with prior_hops.
        """
        attempted_hops: list[dict[str, Any]] = list(prior_hops or [])
        if not user_id:
            return {"result": None, "attempted_hops": attempted_hops}

        if settings_data is None or creds_raw is None:
            settings_data, creds_raw = self._safe_load_user_ai_context(user_id)

        task_routing = settings_data.get("taskRouting", {}) if settings_data else {}
        priority_keys = [
            ("assistant_chat_pref_1", 1, task_routing.get("assistant_chat_pref_1") or task_routing.get("assistant_chat")),
            ("assistant_chat_pref_2", 2, task_routing.get("assistant_chat_pref_2")),
            ("assistant_chat_pref_3", 3, task_routing.get("assistant_chat_pref_3")),
        ]

        active_preferences = [
            (pref_key, rank, str(target).strip()) for pref_key, rank, target in priority_keys
            if target and str(target).strip() and str(target).strip().lower() != "auto"
        ]

        if not active_preferences:
            return {"result": None, "attempted_hops": attempted_hops}

        orchestrator = override_orchestrator or ai_orchestrator
        from app.ai.hub.models import UserAIProfile
        from app.ai.hub.types import CostPolicy

        cost_policy = CostPolicy(settings_data.get("costPolicy", CostPolicy.FREE_ONLY.value)) if settings_data else CostPolicy.FREE_ONLY
        allow_paid = bool(settings_data.get("allowPaidFallback", False)) if settings_data else False

        for pref_key, rank, target_id in active_preferences:
            time_remaining = deadline_time - time.time()
            if time_remaining <= 1.0:
                break

            hop_timeout = min(ASSISTANT_PER_HOP_TIMEOUT_SECONDS, time_remaining)
            hop_start = time.time()
            logger.info(f"[ASSISTANT_PRIORITY] Attempting Priority Tier {rank} ({pref_key} -> '{target_id}')")

            # Decrypt only the targeted credential (or provider's credentials if target_id is a provider name)
            target_lower = target_id.lower()
            if target_lower in ("gemini", "openrouter", "groq"):
                user_creds = self._build_user_credentials(user_id, creds_raw, providers={target_lower})
            else:
                user_creds = self._build_user_credentials(user_id, creds_raw, only_ids={target_id})

            if not user_creds:
                continue

            profile = UserAIProfile(
                user_id=user_id,
                cost_policy=cost_policy,
                allow_paid_fallback=allow_paid,
                allow_assistant_cross_provider_fallback=bool(
                    settings_data.get("allowAssistantCrossProviderFallback", True) if settings_data else True
                ),
                credentials=user_creds,
                task_routing={AITaskType.ASSISTANT_CHAT.value: target_id, "assistant_chat": target_id},
            )

            exec_req = ExecutionRequest(
                task=AITaskType.ASSISTANT_CHAT,
                prompt=prompt,
                system_instruction=system_instruction,
                user_id=user_id,
                temperature=temperature,
                execution_timeout=hop_timeout,
                operation_id=operation_id,
                thinking_budget=0,
                abort_on_auth_error=False,
                prior_hops=list(attempted_hops),
                credential_tier=f"user_priority_{rank}",
                fallback_level_override=rank - 1,
                metadata={"allowed_model_ids": set(explicit_models)} if explicit_models else {},
            )

            try:
                hub_resp = await orchestrator.execute_task(
                    exec_req,
                    profile=profile,
                )
                total_latency = (time.time() - turn_start_time) * 1000

                # Preserve full hop history from orchestrator response (single telemetry already emitted by orchestrator!)
                if hub_resp.attempted_hops:
                    final_hops = hub_resp.attempted_hops
                else:
                    final_hops = attempted_hops + [{
                        "tier": f"user_priority_{rank}",
                        "preference_tier": rank,
                        "target_id": target_id,
                        "provider": hub_resp.provider_used.value if hasattr(hub_resp.provider_used, "value") else str(hub_resp.provider_used),
                        "model": hub_resp.model_used,
                        "credential_id": hub_resp.credential_id_used,
                        "status": "SUCCESS",
                        "latency_ms": round((time.time() - hop_start) * 1000, 2),
                    }]

                logger.info(f"[ASSISTANT_PRIORITY_SUCCESS] Completed via Priority Tier {rank} ({target_id}, model={hub_resp.model_used})")

                result = AssistantExecutionResult(
                    text=hub_resp.text,
                    model_used=hub_resp.model_used,
                    provider_used=hub_resp.provider_used.value if hasattr(hub_resp.provider_used, "value") else str(hub_resp.provider_used),
                    credential_tier=f"user_priority_{rank}",
                    credential_id_used=hub_resp.credential_id_used,
                    attempted_hops=final_hops,
                    latency_ms=total_latency,
                    fallback_level=rank - 1,
                )
                return {"result": result, "attempted_hops": final_hops}

            except Exception as e:
                hop_latency = (time.time() - hop_start) * 1000
                logger.warning(f"[ASSISTANT_PRIORITY_FAILED] Priority Tier {rank} ({target_id}) failed: {e}")
                attempted_hops.append({
                    "tier": f"user_priority_{rank}",
                    "preference_tier": rank,
                    "target_id": target_id,
                    "status": "FAILED",
                    "error": str(e),
                    "latency_ms": round(hop_latency, 2),
                })
                code = getattr(e, "code", None) or getattr(e, "status_code", None)
                if code == 400 or isinstance(e, (AIRequestError, AIOutputValidationError)):
                    raise e

        return {"result": None, "attempted_hops": attempted_hops}

    async def _attempt_cross_provider_free_backup(
        self,
        user_id: str,
        prompt: str,
        system_instruction: str,
        turn_start_time: float,
        deadline_time: float,
        settings_data: dict[str, Any],
        creds_raw: list[dict[str, Any]],
        attempted_hops: list[dict[str, Any]],
        override_orchestrator: Optional[AIOrchestrator] = None,
        operation_id: Optional[str] = None,
        temperature: float = 0.7,
    ) -> Optional[AssistantExecutionResult]:
        """Fast free-tier cross-provider backup (Groq first, then OpenRouter :free) strictly obeying FREE_ONLY."""
        allow_cross = bool(settings_data.get("allowAssistantCrossProviderFallback", True)) if settings_data else True
        if not allow_cross:
            return None

        time_remaining = deadline_time - time.time()
        if time_remaining <= 1.0:
            return None

        from app.ai.hub.models import UserAIProfile
        from app.ai.hub.types import CostPolicy

        # Build ONLY active Groq/OpenRouter credentials with FREE_TIER strictly enforced
        free_creds = self._build_user_credentials(
            user_id, creds_raw, providers={"groq", "openrouter"}
        )
        # Check whether env server keys exist even without user creds
        has_env_groq = bool(settings.GROQ_API_KEY and settings.GROQ_API_KEY.strip())
        has_env_openrouter = bool(settings.OPENROUTER_API_KEY and settings.OPENROUTER_API_KEY.strip())
        if not free_creds and not has_env_groq and not has_env_openrouter:
            return None

        orchestrator = override_orchestrator or ai_orchestrator
        # Always strictly enforce FREE_ONLY / allow_paid_fallback=False for automatic cross-provider chat backup
        profile = UserAIProfile(
            user_id=user_id,
            cost_policy=CostPolicy.FREE_ONLY,
            allow_paid_fallback=False,
            allow_assistant_cross_provider_fallback=True,
            provider_priority=[ProviderType.GROQ, ProviderType.OPENROUTER],
            credentials=free_creds,
            task_routing={},
        )
        exec_req = ExecutionRequest(
            task=AITaskType.ASSISTANT_CHAT,
            prompt=prompt,
            system_instruction=system_instruction,
            user_id=user_id,
            temperature=temperature,
            execution_timeout=min(ASSISTANT_PER_HOP_TIMEOUT_SECONDS, time_remaining),
            operation_id=operation_id,
            abort_on_auth_error=False,
            prior_hops=list(attempted_hops),
            credential_tier="cross_provider_free_backup",
            fallback_level_override=3,
        )

        try:
            hub_resp = await orchestrator.execute_task(exec_req, profile=profile)
            total_latency = (time.time() - turn_start_time) * 1000
            prov_str = hub_resp.provider_used.value if hasattr(hub_resp.provider_used, "value") else str(hub_resp.provider_used)
            logger.info(
                f"[ASSISTANT_CROSS_PROVIDER_SUCCESS] Completed via free backup {prov_str}:{hub_resp.model_used}"
            )
            return AssistantExecutionResult(
                text=hub_resp.text,
                model_used=hub_resp.model_used,
                provider_used=prov_str,
                credential_tier="cross_provider_free_backup",
                credential_id_used=hub_resp.credential_id_used,
                attempted_hops=hub_resp.attempted_hops or attempted_hops,
                latency_ms=total_latency,
                fallback_level=3,
            )
        except Exception as e:
            logger.warning(f"[ASSISTANT_CROSS_PROVIDER_FAILED] Cross-provider free backup failed: {e}")
            attempted_hops.append({
                "tier": "cross_provider_free_backup",
                "status": "FAILED",
                "error": str(e),
            })
            return None

    def _safe_record_telemetry(
        self,
        user_id: str,
        success: bool,
        model_used: str,
        credential_tier: str,
        credential_id_used: str,
        latency_ms: float,
        hops: list[dict[str, Any]],
        fallback_level: int,
        failure_category: Optional[str] = None,
        operation_id: Optional[str] = None,
        provider_used: str = "gemini",
        ttft_ms: Optional[float] = None,
        prompt_mode: Optional[str] = None,
    ) -> None:
        """Safely persist execution telemetry in Cloud Firestore / in-memory repository without leaking secrets."""
        try:
            import uuid
            from app.db.repositories.ai_telemetry_repo import ai_telemetry_repo

            exec_id = f"exec_{uuid.uuid4().hex[:12]}"
            op_id = operation_id or f"op_assistant_{uuid.uuid4().hex[:10]}"
            now_iso = datetime.now(UTC).isoformat()

            record_payload: dict[str, Any] = {
                "executionId": exec_id,
                "userId": user_id,
                "operationId": op_id,
                "task": AITaskType.ASSISTANT_CHAT.value,
                "providerUsed": provider_used,
                "modelUsed": model_used,
                "credentialIdUsed": credential_id_used,
                "success": success,
                "latencyMs": round(latency_ms, 2),
                "totalMs": round(latency_ms, 2),
                "fallbackLevel": fallback_level,
                "hopsCount": max(1, len(hops)),
                "failureCategory": failure_category,
                "costTier": "FREE",
                "preferenceConfigured": False,
                "preferredCredentialId": None,
                "preferredRouteSkipped": False,
                "preferredRouteSkipReason": None,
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
            logger.warning(f"Could not record assistant AI telemetry for user {user_id}: {err}")

    async def _run_dedicated_pool_phase(
        self,
        dedicated_keys: list[tuple[str, str]],
        models: list[str],
        user_id: str,
        prompt: str,
        system_instruction: str,
        temperature: float,
        turn_start_time: float,
        deadline_time: float,
        total_deadline_seconds: float,
        attempted_hops: list[dict[str, Any]],
        client_factory: Optional[Callable[[str], Any]] = None,
        operation_id: Optional[str] = None,
        orchestrator: Optional[AIOrchestrator] = None,
    ) -> Optional[AssistantExecutionResult]:
        """Run one pass over dedicated Gemini keys for the specified model list, recording cooldowns in HealthRegistry."""
        registry = (orchestrator or ai_orchestrator).health_registry

        for key_idx, (key_name, api_key_val) in enumerate(dedicated_keys):
            cred_id = f"server_{key_name}"
            if self.is_key_in_cooldown(key_name):
                logger.info(f"[ASSISTANT_FALLBACK] Skipping '{key_name}' (currently in cooldown)")
                continue

            key_dead = False

            for model_idx, model_id in enumerate(models):
                if registry.is_model_in_cooldown(user_id, cred_id, model_id):
                    logger.info(f"[ASSISTANT_FALLBACK] Skipping {key_name}:{model_id} (active cooldown)")
                    continue

                time_remaining = deadline_time - time.time()
                if time_remaining <= 1.0:
                    self._safe_record_telemetry(
                        user_id=user_id,
                        success=False,
                        model_used=models[0] if models else "gemini-3.5-flash-lite",
                        credential_tier="dedicated_pool",
                        credential_id_used="server_dedicated_pool",
                        latency_ms=(time.time() - turn_start_time) * 1000,
                        hops=attempted_hops,
                        fallback_level=0,
                        failure_category="AITimeoutError",
                        operation_id=operation_id,
                    )
                    raise AITimeoutError(
                        f"Assistant turn exceeded overall deadline of {total_deadline_seconds}s before completing."
                    )

                per_call_timeout = min(ASSISTANT_PER_HOP_TIMEOUT_SECONDS, time_remaining)
                hop_start = time.time()

                try:
                    text_output = await self._call_gemini_api(
                        api_key=api_key_val,
                        model_id=model_id,
                        prompt=prompt,
                        system_instruction=system_instruction,
                        temperature=temperature,
                        timeout=per_call_timeout,
                        client_factory=client_factory,
                    )

                    hop_latency = (time.time() - hop_start) * 1000
                    total_latency = (time.time() - turn_start_time) * 1000

                    attempted_hops.append({
                        "tier": "dedicated_pool",
                        "key_name": key_name,
                        "provider": "gemini",
                        "model": model_id,
                        "credential_id": cred_id,
                        "status": "SUCCESS",
                        "latency_ms": round(hop_latency, 2),
                    })

                    fallback_level = 0
                    if key_idx > 0:
                        fallback_level = 2
                    elif model_idx > 0:
                        fallback_level = 1

                    logger.info(
                        f"[ASSISTANT_SUCCESS] Completed via dedicated pool key='{key_name}' "
                        f"model='{model_id}' (fallback_level={fallback_level})"
                    )

                    self._safe_record_telemetry(
                        user_id=user_id,
                        success=True,
                        model_used=model_id,
                        credential_tier=key_name,
                        credential_id_used=cred_id,
                        latency_ms=total_latency,
                        hops=attempted_hops,
                        fallback_level=fallback_level,
                        operation_id=operation_id,
                    )

                    return AssistantExecutionResult(
                        text=text_output,
                        model_used=model_id,
                        provider_used="gemini",
                        credential_tier=key_name,
                        credential_id_used=cred_id,
                        attempted_hops=attempted_hops,
                        latency_ms=total_latency,
                        fallback_level=fallback_level,
                    )

                except Exception as raw_e:
                    hop_latency = (time.time() - hop_start) * 1000
                    classified_err = self._gemini_adapter.classify_error(raw_e, model_id)
                    err_cls = classified_err.__class__.__name__

                    attempted_hops.append({
                        "tier": "dedicated_pool",
                        "key_name": key_name,
                        "provider": "gemini",
                        "model": model_id,
                        "credential_id": cred_id,
                        "status": "FAILED",
                        "error": err_cls,
                        "error_category": err_cls,
                        "latency_ms": round(hop_latency, 2),
                    })

                    logger.warning(
                        f"[ASSISTANT_HOP_FAILED] key='{key_name}' model='{model_id}' "
                        f"error={err_cls}: {classified_err}"
                    )

                    code = getattr(raw_e, "code", None) or getattr(raw_e, "status_code", None)
                    raw_msg_lower = str(raw_e).lower()

                    # 1. Validation / Client Error (400): ABORT IMMEDIATELY.
                    if (
                        code == 400
                        or "400" in raw_msg_lower
                        or isinstance(classified_err, (AIRequestError, AIOutputValidationError))
                    ):
                        logger.error(
                            f"[ASSISTANT_ABORT] Request validation error encountered on {model_id}. "
                            "Aborting turn without cycling credentials."
                        )
                        self._safe_record_telemetry(
                            user_id=user_id,
                            success=False,
                            model_used=model_id,
                            credential_tier=key_name,
                            credential_id_used=cred_id,
                            latency_ms=hop_latency,
                            hops=attempted_hops,
                            fallback_level=0,
                            failure_category=err_cls,
                            operation_id=operation_id,
                        )
                        if isinstance(classified_err, (AIRequestError, AIOutputValidationError)):
                            raise classified_err
                        raise AIRequestError(f"Malformed request to model {model_id}: {raw_e}", model=model_id, status_code=400)

                    # 2. Granular Auth Error: 403 benches ONLY model; 401 benches whole key
                    if code == 403 or "403" in raw_msg_lower:
                        registry.set_model_cooldown(user_id, cred_id, model_id, duration_seconds=600.0)
                        continue

                    if (
                        code == 401
                        or "401" in raw_msg_lower
                        or "unauthenticated" in raw_msg_lower
                        or "api_key_invalid" in raw_msg_lower
                        or isinstance(classified_err, AIAuthenticationError)
                    ):
                        logger.error(f"[ASSISTANT_AUTH_FAIL] Dedicated key '{key_name}' is invalid. Putting into cooldown.")
                        self.mark_key_cooldown(key_name, duration_seconds=600.0)
                        registry.set_credential_health(user_id, cred_id, CredentialHealth.INVALID_KEY, duration_seconds=600.0)
                        key_dead = True
                        break

                    # 3. Rate Limit / Quota Exhaustion (429):
                    if isinstance(classified_err, AIRateLimitError):
                        if getattr(classified_err, "is_project_quota_exhausted", False):
                            logger.warning(
                                f"[ASSISTANT_QUOTA_EXHAUSTED] Dedicated key '{key_name}' has exhausted project quota. "
                                "Advancing to next key."
                            )
                            self.mark_key_cooldown(key_name, duration_seconds=600.0)
                            key_dead = True
                            break
                        ra = getattr(classified_err, "retry_after", None)
                        dur = max(30.0, min(float(ra), 120.0)) if ra is not None else 60.0
                        registry.set_model_cooldown(user_id, cred_id, model_id, duration_seconds=dur)
                        continue

                    # 4. 503/504/Timeout -> 120s cooldown in shared HealthRegistry
                    if isinstance(classified_err, (AIServiceUnavailableError, AITimeoutError)) or code in (503, 504):
                        registry.set_model_cooldown(user_id, cred_id, model_id, duration_seconds=120.0)
                        continue

                    if isinstance(classified_err, AITransientError):
                        registry.set_model_cooldown(user_id, cred_id, model_id, duration_seconds=60.0)
                        continue

                    # 5. Model Unavailable / 404 -> 3600s cooldown
                    if isinstance(classified_err, AIProviderUnavailableError) or code == 404:
                        registry.set_model_cooldown(user_id, cred_id, model_id, duration_seconds=3600.0)
                        continue

            if key_dead:
                continue

        return None

    async def execute_turn(
        self,
        prompt: str,
        system_instruction: str,
        user_id: str,
        temperature: float = 0.7,
        total_deadline_seconds: float = ASSISTANT_DEFAULT_TURN_DEADLINE_SECONDS,
        model_chain: Optional[list[str]] = None,
        override_keys: Optional[list[tuple[str, str]]] = None,
        override_orchestrator: Optional[AIOrchestrator] = None,
        client_factory: Optional[Callable[[str], Any]] = None,
        operation_id: Optional[str] = None,
    ) -> AssistantExecutionResult:
        """Execute assistant chat request using Wave 1 fast-first fallback hierarchy.

        Sequence:
        1. Preferred key (pref_1) -> Flash Lite (8s/hop)
        2. Backup keys (pref_2, pref_3, dedicated server pool) -> Flash Lite first
        3. Cross-provider fast free backup (Groq / OpenRouter :free, if enabled)
        4. Standard Flash models (3.5/3.6/3.7/3.8) only if fast tiers fail and time remains
        """
        turn_start_time = time.time()
        deadline_time = turn_start_time + total_deadline_seconds
        attempted_hops: list[dict[str, Any]] = []
        orchestrator = override_orchestrator or ai_orchestrator

        models = model_chain or DEFAULT_ASSISTANT_MODEL_CHAIN
        if model_chain is not None:
            fast_models = list(model_chain)
            slow_models: list[str] = []
        else:
            fast_models = [m for m in models if "lite" in m.lower()] or list(models)
            slow_models = [m for m in models if m not in fast_models]

        dedicated_keys = override_keys if override_keys is not None else self.get_configured_dedicated_keys()
        settings_data, creds_raw = (
            await anyio.to_thread.run_sync(self._safe_load_user_ai_context, user_id)
            if override_keys is None
            else ({}, [])
        )

        # Phase 1: User priority keys -> Flash Lite first (skipping cooled-down models)
        if override_keys is None:
            priority_exec = await self._attempt_user_priority_routes(
                user_id=user_id,
                prompt=prompt,
                system_instruction=system_instruction,
                turn_start_time=turn_start_time,
                deadline_time=deadline_time,
                override_orchestrator=orchestrator,
                operation_id=operation_id,
                temperature=temperature,
                settings_data=settings_data,
                creds_raw=creds_raw,
                prior_hops=attempted_hops,
                explicit_models=fast_models,
            )
            if priority_exec.get("result"):
                return priority_exec["result"]
            attempted_hops = priority_exec.get("attempted_hops", attempted_hops)

        # Phase 2: Dedicated server pool -> Flash Lite first
        pool_res = await self._run_dedicated_pool_phase(
            dedicated_keys=dedicated_keys,
            models=fast_models,
            user_id=user_id,
            prompt=prompt,
            system_instruction=system_instruction,
            temperature=temperature,
            turn_start_time=turn_start_time,
            deadline_time=deadline_time,
            total_deadline_seconds=total_deadline_seconds,
            attempted_hops=attempted_hops,
            client_factory=client_factory,
            operation_id=operation_id,
            orchestrator=orchestrator,
        )
        if pool_res is not None:
            return pool_res

        # Phase 3: Cross-provider fast free backup (Groq first, OpenRouter :free second)
        if override_keys is None:
            cross_res = await self._attempt_cross_provider_free_backup(
                user_id=user_id,
                prompt=prompt,
                system_instruction=system_instruction,
                turn_start_time=turn_start_time,
                deadline_time=deadline_time,
                settings_data=settings_data,
                creds_raw=creds_raw,
                attempted_hops=attempted_hops,
                override_orchestrator=orchestrator,
                operation_id=operation_id,
                temperature=temperature,
            )
            if cross_res is not None:
                return cross_res

        # Phase 4: Standard Flash models only if fast tiers failed and turn time remains
        if slow_models:
            slow_pool_res = await self._run_dedicated_pool_phase(
                dedicated_keys=dedicated_keys,
                models=slow_models,
                user_id=user_id,
                prompt=prompt,
                system_instruction=system_instruction,
                temperature=temperature,
                turn_start_time=turn_start_time,
                deadline_time=deadline_time,
                total_deadline_seconds=total_deadline_seconds,
                attempted_hops=attempted_hops,
                client_factory=client_factory,
                operation_id=operation_id,
                orchestrator=orchestrator,
            )
            if slow_pool_res is not None:
                return slow_pool_res

        # Final Fallback -> Existing JobFinder Task Routing Map via singleton orchestrator
        logger.warning(
            "[ASSISTANT_FALLBACK] Fast & dedicated Gemini pools exhausted. "
            "Falling back to existing JobFinder Task Routing Map."
        )

        time_remaining = deadline_time - time.time()
        if time_remaining <= 1.0:
            raise AITimeoutError(
                f"Assistant turn timed out after exhausting dedicated pool ({total_deadline_seconds}s limit)."
            )

        exec_req = ExecutionRequest(
            task=AITaskType.ASSISTANT_CHAT,
            prompt=prompt,
            system_instruction=system_instruction,
            user_id=user_id,
            temperature=temperature,
            execution_timeout=min(ASSISTANT_PER_HOP_TIMEOUT_SECONDS, time_remaining),
            operation_id=operation_id,
            thinking_budget=0,
            abort_on_auth_error=False,
            prior_hops=list(attempted_hops),
            credential_tier="task_routing_map",
            fallback_level_override=3,
        )

        try:
            hub_resp = await orchestrator.execute_task(exec_req)
            total_latency = (time.time() - turn_start_time) * 1000

            for hop in hub_resp.attempted_hops:
                attempted_hops.append({
                    "tier": "task_routing_map",
                    "provider": hop.get("provider"),
                    "model": hop.get("model"),
                    "credential_id": hop.get("credential_id"),
                    "status": hop.get("status"),
                    "latency_ms": hop.get("latency_ms"),
                })

            return AssistantExecutionResult(
                text=hub_resp.text,
                model_used=hub_resp.model_used,
                provider_used=hub_resp.provider_used.value
                if hasattr(hub_resp.provider_used, "value")
                else str(hub_resp.provider_used),
                credential_tier="task_routing_map",
                credential_id_used=hub_resp.credential_id_used,
                attempted_hops=attempted_hops,
                latency_ms=total_latency,
                fallback_level=3,
            )
        except Exception as hub_err:
            attempted_hops.append({
                "tier": "task_routing_map",
                "status": "FAILED",
                "error": str(hub_err),
            })
            raise hub_err

    async def execute_turn_stream(
        self,
        prompt: str,
        system_instruction: str,
        user_id: str,
        temperature: float = 0.7,
        total_deadline_seconds: float = ASSISTANT_DEFAULT_TURN_DEADLINE_SECONDS,
        model_chain: Optional[list[str]] = None,
        override_keys: Optional[list[tuple[str, str]]] = None,
        override_orchestrator: Optional[AIOrchestrator] = None,
        client_factory: Optional[Callable[[str], Any]] = None,
        operation_id: Optional[str] = None,
        prompt_mode: str = "grounded",
        is_disconnected: Optional[Callable[[], Awaitable[bool]]] = None,
    ) -> AsyncIterator[dict[str, Any]]:
        """Stream an assistant turn following Wave 1 fast-first order with single telemetry write.

        Yields dict events:
          - {"type": "status", "phase": "routing"|"switching_backup", "label": ...}
          - {"type": "token", "delta": "..."}
          - {"type": "complete", "result": AssistantExecutionResult, "ttft_ms": float|None, "total_ms": float}
          - {"type": "midstream_error", "code": str, "message": str}

        Invariants:
          - Pre-first-token failures record cooldowns in singleton HealthRegistry and fail over cleanly.
          - Mid-stream failures (after >= 1 token emitted) terminate immediately with midstream_error
            and NEVER concatenate another model's output.
          - Emits strictly 1 Firestore telemetry record per turn (skip_telemetry=True on sub-calls).
        """
        turn_start_time = time.time()
        deadline_time = turn_start_time + total_deadline_seconds
        attempted_hops: list[dict[str, Any]] = []
        orchestrator = override_orchestrator or ai_orchestrator
        registry = orchestrator.health_registry
        telemetry_emitted = False

        def _emit_single_telemetry(
            *,
            success: bool,
            model_used: str,
            provider_used: str,
            credential_tier: str,
            credential_id_used: str,
            fallback_level: int,
            failure_category: Optional[str] = None,
            ttft_ms: Optional[float] = None,
        ) -> None:
            nonlocal telemetry_emitted
            if telemetry_emitted:
                return
            telemetry_emitted = True
            self._safe_record_telemetry(
                user_id=user_id,
                success=success,
                model_used=model_used,
                provider_used=provider_used,
                credential_tier=credential_tier,
                credential_id_used=credential_id_used,
                latency_ms=(time.time() - turn_start_time) * 1000,
                hops=attempted_hops,
                fallback_level=fallback_level,
                failure_category=failure_category,
                operation_id=operation_id,
                ttft_ms=ttft_ms,
                prompt_mode=prompt_mode,
            )

        models = model_chain or DEFAULT_ASSISTANT_MODEL_CHAIN
        if model_chain is not None:
            fast_models = list(model_chain)
            slow_models: list[str] = []
        else:
            fast_models = [m for m in models if "lite" in m.lower()] or list(models)
            slow_models = [m for m in models if m not in fast_models]

        dedicated_keys = override_keys if override_keys is not None else self.get_configured_dedicated_keys()
        settings_data, creds_raw = (
            await anyio.to_thread.run_sync(self._safe_load_user_ai_context, user_id)
            if override_keys is None
            else ({}, [])
        )

        from app.ai.hub.models import UserAIProfile
        from app.ai.hub.types import CostPolicy

        cost_policy = (
            CostPolicy(settings_data.get("costPolicy", CostPolicy.FREE_ONLY.value))
            if settings_data
            else CostPolicy.FREE_ONLY
        )
        allow_paid = bool(settings_data.get("allowPaidFallback", False)) if settings_data else False
        allow_cross = (
            bool(settings_data.get("allowAssistantCrossProviderFallback", True))
            if settings_data
            else True
        )

        async def _check_disconnected() -> bool:
            if is_disconnected is None:
                return False
            try:
                return await is_disconnected()
            except Exception:
                return False

        async def _run_orch_stream(
            exec_req: ExecutionRequest,
            profile: Optional[UserAIProfile],
            credential_tier: str,
            fallback_level: int,
        ) -> AsyncIterator[dict[str, Any]]:
            nonlocal attempted_hops
            async for evt in orchestrator.execute_stream(exec_req, profile=profile):
                if await _check_disconnected():
                    return
                etype = evt.get("type")
                if etype in ("status", "token"):
                    yield evt
                elif etype == "midstream_error":
                    attempted_hops = evt.get("attempted_hops") or attempted_hops
                    last_hop = attempted_hops[-1] if attempted_hops else {}
                    _emit_single_telemetry(
                        success=False,
                        model_used=str(last_hop.get("model", "unknown")),
                        provider_used=str(last_hop.get("provider", "gemini")),
                        credential_tier=credential_tier,
                        credential_id_used=str(last_hop.get("credential_id", "unknown")),
                        fallback_level=fallback_level,
                        failure_category=evt.get("code", "MidstreamError"),
                        ttft_ms=evt.get("ttft_ms"),
                    )
                    yield evt
                    return
                elif etype == "complete":
                    hub_resp = evt["response"]
                    attempted_hops = hub_resp.attempted_hops or attempted_hops
                    prov_str = (
                        hub_resp.provider_used.value
                        if hasattr(hub_resp.provider_used, "value")
                        else str(hub_resp.provider_used)
                    )
                    total_latency = (time.time() - turn_start_time) * 1000
                    ttft_ms = evt.get("ttft_ms")
                    _emit_single_telemetry(
                        success=True,
                        model_used=hub_resp.model_used,
                        provider_used=prov_str,
                        credential_tier=credential_tier,
                        credential_id_used=hub_resp.credential_id_used,
                        fallback_level=fallback_level,
                        ttft_ms=ttft_ms,
                    )
                    yield {
                        "type": "complete",
                        "result": AssistantExecutionResult(
                            text=hub_resp.text,
                            model_used=hub_resp.model_used,
                            provider_used=prov_str,
                            credential_tier=credential_tier,
                            credential_id_used=hub_resp.credential_id_used,
                            attempted_hops=attempted_hops,
                            latency_ms=total_latency,
                            fallback_level=fallback_level,
                        ),
                        "ttft_ms": ttft_ms,
                        "total_ms": total_latency,
                    }
                    return

        async def _stream_dedicated_phase(
            phase_models: list[str],
        ) -> AsyncIterator[dict[str, Any]]:
            for key_idx, (key_name, api_key_val) in enumerate(dedicated_keys):
                if await _check_disconnected():
                    return
                cred_id = f"server_{key_name}"
                if self.is_key_in_cooldown(key_name):
                    continue
                key_dead = False
                for model_idx, model_id in enumerate(phase_models):
                    if await _check_disconnected():
                        return
                    if registry.is_model_in_cooldown(user_id, cred_id, model_id):
                        continue
                    time_remaining = deadline_time - time.time()
                    if time_remaining <= 1.0:
                        _emit_single_telemetry(
                            success=False,
                            model_used=model_id,
                            provider_used="gemini",
                            credential_tier="dedicated_pool",
                            credential_id_used="server_dedicated_pool",
                            fallback_level=0,
                            failure_category="AITimeoutError",
                        )
                        raise AITimeoutError(
                            f"Assistant turn exceeded overall deadline of {total_deadline_seconds}s before completing."
                        )

                    per_call_timeout = min(ASSISTANT_PER_HOP_TIMEOUT_SECONDS, time_remaining)
                    hop_start = time.time()
                    phase = "switching_backup" if attempted_hops else "routing"
                    label = (
                        f"Switching to backup ({model_id})..."
                        if attempted_hops
                        else f"Routing to {model_id}..."
                    )
                    yield {"type": "status", "phase": phase, "label": label, "provider": "gemini", "model": model_id}

                    emitted_any = False
                    chunks: list[str] = []
                    ttft_ms: Optional[float] = None
                    try:
                        stream_kwargs: dict[str, Any] = {"api_key": api_key_val, "thinking_budget": 0}
                        if client_factory is not None:
                            stream_kwargs["client"] = client_factory(api_key_val)
                        async for delta in self._gemini_adapter.generate_text_stream(
                            model=model_id,
                            prompt=prompt,
                            system_instruction=system_instruction,
                            temperature=temperature,
                            timeout=per_call_timeout,
                            **stream_kwargs,
                        ):
                            if await _check_disconnected():
                                return
                            if not delta:
                                continue
                            if not emitted_any:
                                emitted_any = True
                                ttft_ms = (time.time() - turn_start_time) * 1000
                            chunks.append(delta)
                            yield {"type": "token", "delta": delta}

                        full_text = "".join(chunks)
                        hop_latency = (time.time() - hop_start) * 1000
                        total_latency = (time.time() - turn_start_time) * 1000
                        attempted_hops.append({
                            "tier": "dedicated_pool",
                            "key_name": key_name,
                            "provider": "gemini",
                            "model": model_id,
                            "credential_id": cred_id,
                            "status": "SUCCESS",
                            "latency_ms": round(hop_latency, 2),
                        })
                        fallback_level = 2 if key_idx > 0 else (1 if model_idx > 0 else 0)
                        _emit_single_telemetry(
                            success=True,
                            model_used=model_id,
                            provider_used="gemini",
                            credential_tier=key_name,
                            credential_id_used=cred_id,
                            fallback_level=fallback_level,
                            ttft_ms=ttft_ms,
                        )
                        yield {
                            "type": "complete",
                            "result": AssistantExecutionResult(
                                text=full_text,
                                model_used=model_id,
                                provider_used="gemini",
                                credential_tier=key_name,
                                credential_id_used=cred_id,
                                attempted_hops=attempted_hops,
                                latency_ms=total_latency,
                                fallback_level=fallback_level,
                            ),
                            "ttft_ms": ttft_ms,
                            "total_ms": total_latency,
                        }
                        return
                    except asyncio.CancelledError:
                        raise
                    except Exception as raw_e:
                        hop_latency = (time.time() - hop_start) * 1000
                        classified_err = self._gemini_adapter.classify_error(raw_e, model_id)
                        err_cls = classified_err.__class__.__name__
                        attempted_hops.append({
                            "tier": "dedicated_pool",
                            "key_name": key_name,
                            "provider": "gemini",
                            "model": model_id,
                            "credential_id": cred_id,
                            "status": "FAILED",
                            "error": err_cls,
                            "latency_ms": round(hop_latency, 2),
                        })

                        if emitted_any:
                            registry.set_model_cooldown(user_id, cred_id, model_id, duration_seconds=120.0)
                            _emit_single_telemetry(
                                success=False,
                                model_used=model_id,
                                provider_used="gemini",
                                credential_tier=key_name,
                                credential_id_used=cred_id,
                                fallback_level=0,
                                failure_category=err_cls,
                                ttft_ms=ttft_ms,
                            )
                            yield {
                                "type": "midstream_error",
                                "code": err_cls,
                                "message": "The response stream was interrupted. Please try again.",
                            }
                            return

                        code = getattr(raw_e, "code", None) or getattr(raw_e, "status_code", None)
                        raw_msg_lower = str(raw_e).lower()
                        if (
                            code == 400
                            or "400" in raw_msg_lower
                            or isinstance(classified_err, (AIRequestError, AIOutputValidationError))
                        ):
                            _emit_single_telemetry(
                                success=False,
                                model_used=model_id,
                                provider_used="gemini",
                                credential_tier=key_name,
                                credential_id_used=cred_id,
                                fallback_level=0,
                                failure_category=err_cls,
                            )
                            raise classified_err from raw_e

                        if code == 403 or "403" in raw_msg_lower:
                            registry.set_model_cooldown(user_id, cred_id, model_id, duration_seconds=600.0)
                            continue
                        if (
                            code == 401
                            or "401" in raw_msg_lower
                            or "unauthenticated" in raw_msg_lower
                            or "api_key_invalid" in raw_msg_lower
                            or isinstance(classified_err, AIAuthenticationError)
                        ):
                            self.mark_key_cooldown(key_name, duration_seconds=600.0)
                            registry.set_credential_health(user_id, cred_id, CredentialHealth.INVALID_KEY, duration_seconds=600.0)
                            key_dead = True
                            break
                        if isinstance(classified_err, AIRateLimitError):
                            if getattr(classified_err, "is_project_quota_exhausted", False):
                                self.mark_key_cooldown(key_name, duration_seconds=600.0)
                                key_dead = True
                                break
                            ra = getattr(classified_err, "retry_after", None)
                            dur = max(30.0, min(float(ra), 120.0)) if ra is not None else 60.0
                            registry.set_model_cooldown(user_id, cred_id, model_id, duration_seconds=dur)
                            continue
                        if isinstance(classified_err, (AIServiceUnavailableError, AITimeoutError)) or code in (503, 504):
                            registry.set_model_cooldown(user_id, cred_id, model_id, duration_seconds=120.0)
                            continue
                        if isinstance(classified_err, AITransientError):
                            registry.set_model_cooldown(user_id, cred_id, model_id, duration_seconds=60.0)
                            continue
                        if isinstance(classified_err, AIProviderUnavailableError) or code == 404:
                            registry.set_model_cooldown(user_id, cred_id, model_id, duration_seconds=3600.0)
                            continue
                if key_dead:
                    continue

        # Phase 1: User priority keys -> Flash Lite first
        if override_keys is None and user_id:
            task_routing = settings_data.get("taskRouting", {}) if settings_data else {}
            priority_keys = [
                ("assistant_chat_pref_1", 1, task_routing.get("assistant_chat_pref_1") or task_routing.get("assistant_chat")),
                ("assistant_chat_pref_2", 2, task_routing.get("assistant_chat_pref_2")),
                ("assistant_chat_pref_3", 3, task_routing.get("assistant_chat_pref_3")),
            ]
            active_preferences = [
                (pk, rank, str(t).strip())
                for pk, rank, t in priority_keys
                if t and str(t).strip() and str(t).strip().lower() != "auto"
            ]
            for _, rank, target_id in active_preferences:
                if await _check_disconnected():
                    return
                time_remaining = deadline_time - time.time()
                if time_remaining <= 1.0:
                    break
                target_lower = target_id.lower()
                user_creds = (
                    self._build_user_credentials(user_id, creds_raw, providers={target_lower})
                    if target_lower in ("gemini", "openrouter", "groq")
                    else self._build_user_credentials(user_id, creds_raw, only_ids={target_id})
                )
                if not user_creds:
                    continue
                profile = UserAIProfile(
                    user_id=user_id,
                    cost_policy=cost_policy,
                    allow_paid_fallback=allow_paid,
                    allow_assistant_cross_provider_fallback=allow_cross,
                    credentials=user_creds,
                    task_routing={AITaskType.ASSISTANT_CHAT.value: target_id, "assistant_chat": target_id},
                )
                exec_req = ExecutionRequest(
                    task=AITaskType.ASSISTANT_CHAT,
                    prompt=prompt,
                    system_instruction=system_instruction,
                    user_id=user_id,
                    temperature=temperature,
                    execution_timeout=min(ASSISTANT_PER_HOP_TIMEOUT_SECONDS, time_remaining),
                    operation_id=operation_id,
                    thinking_budget=0,
                    abort_on_auth_error=False,
                    prior_hops=list(attempted_hops),
                    credential_tier=f"user_priority_{rank}",
                    fallback_level_override=rank - 1,
                    skip_telemetry=True,
                    metadata={
                        "allowed_model_ids": set(fast_models),
                        "prompt_mode": prompt_mode,
                    },
                )
                try:
                    async for evt in _run_orch_stream(exec_req, profile, f"user_priority_{rank}", rank - 1):
                        yield evt
                        if evt.get("type") in ("complete", "midstream_error"):
                            return
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    code = getattr(e, "code", None) or getattr(e, "status_code", None)
                    if code == 400 or isinstance(e, (AIRequestError, AIOutputValidationError)):
                        _emit_single_telemetry(
                            success=False,
                            model_used="unknown",
                            provider_used="gemini",
                            credential_tier=f"user_priority_{rank}",
                            credential_id_used=target_id,
                            fallback_level=rank - 1,
                            failure_category=e.__class__.__name__,
                        )
                        raise e
                    attempted_hops.append({
                        "tier": f"user_priority_{rank}",
                        "preference_tier": rank,
                        "target_id": target_id,
                        "status": "FAILED",
                        "error": e.__class__.__name__,
                    })

        # Phase 2: Dedicated server pool -> Flash Lite first
        async for evt in _stream_dedicated_phase(fast_models):
            yield evt
            if evt.get("type") in ("complete", "midstream_error"):
                return
        if await _check_disconnected():
            return

        # Phase 3: Cross-provider fast free backup (Groq / OpenRouter :free)
        if override_keys is None and allow_cross:
            time_remaining = deadline_time - time.time()
            free_creds = self._build_user_credentials(user_id, creds_raw, providers={"groq", "openrouter"})
            has_env_groq = bool(settings.GROQ_API_KEY and settings.GROQ_API_KEY.strip())
            has_env_openrouter = bool(settings.OPENROUTER_API_KEY and settings.OPENROUTER_API_KEY.strip())
            if time_remaining > 1.0 and (free_creds or has_env_groq or has_env_openrouter):
                cross_profile = UserAIProfile(
                    user_id=user_id,
                    cost_policy=CostPolicy.FREE_ONLY,
                    allow_paid_fallback=False,
                    allow_assistant_cross_provider_fallback=True,
                    provider_priority=[ProviderType.GROQ, ProviderType.OPENROUTER],
                    credentials=free_creds,
                    task_routing={},
                )
                cross_req = ExecutionRequest(
                    task=AITaskType.ASSISTANT_CHAT,
                    prompt=prompt,
                    system_instruction=system_instruction,
                    user_id=user_id,
                    temperature=temperature,
                    execution_timeout=min(ASSISTANT_PER_HOP_TIMEOUT_SECONDS, time_remaining),
                    operation_id=operation_id,
                    abort_on_auth_error=False,
                    prior_hops=list(attempted_hops),
                    credential_tier="cross_provider_free_backup",
                    fallback_level_override=3,
                    skip_telemetry=True,
                    metadata={"prompt_mode": prompt_mode},
                )
                try:
                    async for evt in _run_orch_stream(cross_req, cross_profile, "cross_provider_free_backup", 3):
                        yield evt
                        if evt.get("type") in ("complete", "midstream_error"):
                            return
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    attempted_hops.append({
                        "tier": "cross_provider_free_backup",
                        "status": "FAILED",
                        "error": e.__class__.__name__,
                    })

        # Phase 4: Standard Flash models last resort
        if slow_models:
            async for evt in _stream_dedicated_phase(slow_models):
                yield evt
                if evt.get("type") in ("complete", "midstream_error"):
                    return
            if await _check_disconnected():
                return

        # Phase 5: Final fallback -> Task Routing Map
        time_remaining = deadline_time - time.time()
        if time_remaining <= 1.0:
            _emit_single_telemetry(
                success=False,
                model_used="unknown",
                provider_used="gemini",
                credential_tier="task_routing_map",
                credential_id_used="exhausted",
                fallback_level=3,
                failure_category="AITimeoutError",
            )
            raise AITimeoutError(
                f"Assistant turn timed out after exhausting dedicated pool ({total_deadline_seconds}s limit)."
            )

        final_req = ExecutionRequest(
            task=AITaskType.ASSISTANT_CHAT,
            prompt=prompt,
            system_instruction=system_instruction,
            user_id=user_id,
            temperature=temperature,
            execution_timeout=min(ASSISTANT_PER_HOP_TIMEOUT_SECONDS, time_remaining),
            operation_id=operation_id,
            thinking_budget=0,
            abort_on_auth_error=False,
            prior_hops=list(attempted_hops),
            credential_tier="task_routing_map",
            fallback_level_override=3,
            skip_telemetry=True,
            metadata={"prompt_mode": prompt_mode},
        )
        try:
            async for evt in _run_orch_stream(final_req, None, "task_routing_map", 3):
                yield evt
                if evt.get("type") in ("complete", "midstream_error"):
                    return
        except asyncio.CancelledError:
            raise
        except Exception as final_err:
            _emit_single_telemetry(
                success=False,
                model_used="unknown",
                provider_used="gemini",
                credential_tier="task_routing_map",
                credential_id_used="exhausted",
                fallback_level=3,
                failure_category=final_err.__class__.__name__,
            )
            raise final_err

    async def _call_gemini_api(
        self,
        api_key: str,
        model_id: str,
        prompt: str,
        system_instruction: str,
        temperature: float,
        timeout: float,
        client_factory: Optional[Callable[[str], Any]] = None,
    ) -> str:
        """Dispatch generation to pooled Google GenAI SDK client with real timeout & ThinkingConfig."""
        effective_timeout = max(1.0, float(timeout))
        if client_factory:
            client = client_factory(api_key)
        else:
            client = get_pooled_gemini_client(api_key, timeout_seconds=effective_timeout)

        thinking_cfg = build_thinking_config(model=model_id, thinking_budget=0)

        def _blocking_call() -> str:
            cfg_kwargs: dict[str, Any] = {
                "temperature": temperature,
                "system_instruction": system_instruction,
            }
            if thinking_cfg is not None:
                cfg_kwargs["thinking_config"] = thinking_cfg
            config = types.GenerateContentConfig(**cfg_kwargs)
            resp = client.models.generate_content(
                model=model_id,
                contents=prompt,
                config=config,
            )
            return resp.text or ""

        try:
            return await asyncio.wait_for(
                asyncio.to_thread(_blocking_call), timeout=effective_timeout + 1.0
            )
        except TimeoutError as te:
            raise AITimeoutError(
                f"Assistant call timed out on {model_id} after {effective_timeout}s: {te}",
                model=model_id,
            ) from te


assistant_fallback_engine = AssistantFallbackEngine()

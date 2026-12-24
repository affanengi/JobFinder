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
import logging
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Callable, Optional

from google import genai
from google.genai import types

from app.ai.adapters.gemini_adapter import GeminiAdapter
from app.ai.errors import (
    AIAuthenticationError,
    AIOutputValidationError,
    AIProviderError,
    AIProviderUnavailableError,
    AIRateLimitError,
    AIRequestError,
    AISafetyError,
    AIServiceUnavailableError,
    AITimeoutError,
    AITransientError,
)
from app.ai.hub.models import ExecutionRequest
from app.ai.hub.orchestrator import AIOrchestrator
from app.ai.hub.types import AITaskType
from app.core.config import settings

logger = logging.getLogger("jobFinder.ai.assistant_fallback")

# Supported Gemini Model Priority Chain for Assistant Chat
DEFAULT_ASSISTANT_MODEL_CHAIN: list[str] = [
    "gemini-3.5-flash-lite",  # Tier 1 Primary: highest quota, ultra-fast
    "gemini-3.1-flash-lite",  # Tier 1 Secondary: high quota backup
    "gemini-3.5-flash",       # Tier 2: high reasoning
    "gemini-3.8-flash",       # Tier 2: high throughput
    "gemini-3.6-flash",       # Tier 2: alternate
    "gemini-3.7-flash",       # Tier 2: advanced
]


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
        """Clear all dedicated key cooldowns (primarily for testing)."""
        self._key_cooldowns.clear()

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
    ) -> dict[str, Any]:
        """Attempt execution via user-configured 3-tier JobFinder AI priority connections.

        Order:
        1. assistant_chat_pref_1 (or assistant_chat) -> 1st Choice (Primary)
        2. assistant_chat_pref_2 -> 2nd Choice (Backup 1)
        3. assistant_chat_pref_3 -> 3rd Choice (Backup 2)
        """
        attempted_hops: list[dict[str, Any]] = []
        if not user_id:
            return {"result": None, "attempted_hops": attempted_hops}

        try:
            from app.db.repositories.ai_credential_repo import ai_credential_repo
            settings_data = ai_credential_repo.get_settings(user_id) or {}
            task_routing = settings_data.get("taskRouting", {})
        except Exception as e:
            logger.warning(f"[ASSISTANT_PRIORITY] Could not load user taskRouting: {e}")
            return {"result": None, "attempted_hops": attempted_hops}

        priority_keys = [
            ("assistant_chat_pref_1", 1, task_routing.get("assistant_chat_pref_1") or task_routing.get("assistant_chat")),
            ("assistant_chat_pref_2", 2, task_routing.get("assistant_chat_pref_2")),
            ("assistant_chat_pref_3", 3, task_routing.get("assistant_chat_pref_3")),
        ]

        active_preferences = [
            (pref_key, rank, target) for pref_key, rank, target in priority_keys
            if target and str(target).strip() and str(target).strip().lower() != "auto"
        ]

        if not active_preferences:
            return {"result": None, "attempted_hops": attempted_hops}

        orchestrator = override_orchestrator or AIOrchestrator()

        for pref_key, rank, target_id in active_preferences:
            time_remaining = deadline_time - time.time()
            if time_remaining <= 1.0:
                break

            hop_start = time.time()
            logger.info(f"[ASSISTANT_PRIORITY] Attempting Priority Tier {rank} ({pref_key} -> '{target_id}')")

            exec_req = ExecutionRequest(
                task=AITaskType.ASSISTANT_CHAT,
                prompt=prompt,
                system_instruction=system_instruction,
                user_id=user_id,
                temperature=temperature,
                execution_timeout=time_remaining,
            )

            try:
                creds_raw = ai_credential_repo.list_credentials(user_id) or []
                from app.ai.hub.crypto import decrypt_api_key
                from app.ai.hub.models import ProjectScope, UserAIProfile, UserCredential
                from app.ai.hub.types import (
                    CredentialHealth,
                    CredentialTier,
                    ProviderType,
                    ScopeType,
                )

                user_creds = []
                for c in creds_raw:
                    if not c.get("enabled", True):
                        continue
                    dec_key = None
                    if c.get("encryptedApiKey"):
                        try:
                            dec_key = decrypt_api_key(c["encryptedApiKey"])
                        except Exception:
                            pass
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
                            id=c.get("credentialId", ""),
                            user_id=user_id,
                            provider=ProviderType(c.get("provider", "gemini")),
                            friendly_name=c.get("friendlyName", ""),
                            encrypted_api_key=c.get("encryptedApiKey", ""),
                            masked_key=c.get("maskedApiKey", ""),
                            decrypted_key=dec_key,
                            cost_tier=CredentialTier(c.get("costTier", CredentialTier.FREE_TIER.value)),
                            project_scope=ps,
                            is_active=c.get("enabled", True),
                            health_status=CredentialHealth.HEALTHY,
                        )
                    )

                profile = UserAIProfile(
                    user_id=user_id,
                    credentials=user_creds,
                    task_routing={AITaskType.ASSISTANT_CHAT.value: str(target_id), "assistant_chat": str(target_id)},
                )

                hub_resp = await orchestrator.execute_task(exec_req, profile=profile)
                hop_latency = (time.time() - hop_start) * 1000
                total_latency = (time.time() - turn_start_time) * 1000

                attempted_hops.append({
                    "tier": f"user_priority_{rank}",
                    "preference_tier": rank,
                    "target_id": target_id,
                    "provider": hub_resp.provider_used.value if hasattr(hub_resp.provider_used, "value") else str(hub_resp.provider_used),
                    "model": hub_resp.model_used,
                    "credential_id": hub_resp.credential_id_used,
                    "status": "SUCCESS",
                    "latency_ms": round(hop_latency, 2),
                })

                logger.info(f"[ASSISTANT_PRIORITY_SUCCESS] Completed via Priority Tier {rank} ({target_id})")

                self._safe_record_telemetry(
                    user_id=user_id,
                    success=True,
                    model_used=hub_resp.model_used,
                    credential_tier=f"user_priority_{rank}",
                    credential_id_used=hub_resp.credential_id_used,
                    latency_ms=total_latency,
                    hops=attempted_hops,
                    fallback_level=rank - 1,
                    operation_id=operation_id,
                )

                result = AssistantExecutionResult(
                    text=hub_resp.text,
                    model_used=hub_resp.model_used,
                    provider_used=hub_resp.provider_used.value if hasattr(hub_resp.provider_used, "value") else str(hub_resp.provider_used),
                    credential_tier=f"user_priority_{rank}",
                    credential_id_used=hub_resp.credential_id_used,
                    attempted_hops=attempted_hops,
                    latency_ms=total_latency,
                    fallback_level=rank - 1,
                )
                return {"result": result, "attempted_hops": attempted_hops}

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
    ) -> None:
        """Safely persist execution telemetry in Cloud Firestore / in-memory repository without leaking secrets."""
        try:
            import uuid
            from app.db.repositories.ai_telemetry_repo import ai_telemetry_repo

            exec_id = f"exec_{uuid.uuid4().hex[:12]}"
            op_id = operation_id or f"op_assistant_{uuid.uuid4().hex[:10]}"
            now_iso = datetime.now(UTC).isoformat()

            ai_telemetry_repo.record_execution(
                user_id=user_id,
                record={
                    "executionId": exec_id,
                    "userId": user_id,
                    "operationId": op_id,
                    "task": AITaskType.ASSISTANT_CHAT.value,
                    "providerUsed": "gemini",
                    "modelUsed": model_used,
                    "credentialIdUsed": credential_id_used,
                    "success": success,
                    "latencyMs": round(latency_ms, 2),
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
                },
            )
        except Exception as err:
            logger.warning(f"Could not record assistant AI telemetry for user {user_id}: {err}")

    async def execute_turn(
        self,
        prompt: str,
        system_instruction: str,
        user_id: str,
        temperature: float = 0.7,
        total_deadline_seconds: float = 45.0,
        model_chain: Optional[list[str]] = None,
        override_keys: Optional[list[tuple[str, str]]] = None,
        override_orchestrator: Optional[AIOrchestrator] = None,
        client_factory: Optional[Callable[[str], Any]] = None,
        operation_id: Optional[str] = None,
    ) -> AssistantExecutionResult:
        """Execute assistant chat request using the deterministic fallback hierarchy.

        Sequence:
        Dedicated Key 1 -> Models
        -> Dedicated Key 2 -> Models
        -> Optional Dedicated Key 3 -> Models
        -> Final Fallback: Existing JobFinder Task Routing Map
        """
        turn_start_time = time.time()
        deadline_time = turn_start_time + total_deadline_seconds
        attempted_hops: list[dict[str, Any]] = []

        models = model_chain or DEFAULT_ASSISTANT_MODEL_CHAIN
        dedicated_keys = override_keys if override_keys is not None else self.get_configured_dedicated_keys()

        # Step 0: User-configured JobFinder AI Priority Connections (1st Choice -> 2nd Choice -> 3rd Choice)
        priority_exec = await self._attempt_user_priority_routes(
            user_id=user_id,
            prompt=prompt,
            system_instruction=system_instruction,
            turn_start_time=turn_start_time,
            deadline_time=deadline_time,
            override_orchestrator=override_orchestrator,
            operation_id=operation_id,
            temperature=temperature,
        )
        if priority_exec.get("result"):
            return priority_exec["result"]
        if priority_exec.get("attempted_hops"):
            attempted_hops.extend(priority_exec["attempted_hops"])

        # Step 1: Iterate through Dedicated Gemini Key Pool (Safety Net Tier 1)
        for key_idx, (key_name, api_key_val) in enumerate(dedicated_keys):
            if self.is_key_in_cooldown(key_name):
                logger.info(f"[ASSISTANT_FALLBACK] Skipping '{key_name}' (currently in cooldown)")
                continue

            # Flag to detect if an entire key is dead (e.g. 401 invalid key or project quota exhaustion)
            key_dead = False

            for model_idx, model_id in enumerate(models):
                # Check turn deadline before each attempt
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

                per_call_timeout = min(15.0, time_remaining)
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
                        "credential_id": f"server_{key_name}",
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
                        credential_id_used=f"server_{key_name}",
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
                        credential_id_used=f"server_{key_name}",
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
                        "credential_id": f"server_{key_name}",
                        "status": "FAILED",
                        "error": err_cls,
                        "error_category": err_cls,
                        "latency_ms": round(hop_latency, 2),
                    })

                    logger.warning(
                        f"[ASSISTANT_HOP_FAILED] key='{key_name}' model='{model_id}' "
                        f"error={err_cls}: {classified_err}"
                    )

                    # Extract status code if available
                    code = getattr(raw_e, "code", None) or getattr(raw_e, "status_code", None)
                    raw_msg_lower = str(raw_e).lower()

                    # CRITICAL ERROR CLASSIFICATION LOGIC:
                    # 1. Validation / Client Error (400): ABORT IMMEDIATELY.
                    # Never rotate keys for malformed prompts or invalid request schemas.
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
                            credential_id_used=f"server_{key_name}",
                            latency_ms=hop_latency,
                            hops=attempted_hops,
                            fallback_level=0,
                            failure_category=err_cls,
                            operation_id=operation_id,
                        )
                        if isinstance(classified_err, (AIRequestError, AIOutputValidationError)):
                            raise classified_err
                        raise AIRequestError(f"Malformed request to model {model_id}: {raw_e}", model=model_id, status_code=400)

                    # 2. Authentication Error (401 / 403): Invalid Key.
                    # Immediately invalidate this key for cooldown and advance to next key.
                    if (
                        code in (401, 403)
                        or "401" in raw_msg_lower
                        or "403" in raw_msg_lower
                        or "unauthenticated" in raw_msg_lower
                        or "api_key_invalid" in raw_msg_lower
                        or isinstance(classified_err, AIAuthenticationError)
                    ):
                        logger.error(f"[ASSISTANT_AUTH_FAIL] Dedicated key '{key_name}' is invalid. Putting into cooldown.")
                        self.mark_key_cooldown(key_name, duration_seconds=600.0)
                        key_dead = True
                        break  # Break inner model loop, advance to next key

                    # 3. Rate Limit / Quota Exhaustion (429):
                    if isinstance(classified_err, AIRateLimitError):
                        # If project/key quota is completely exhausted (RPD limit reached), advance key
                        if getattr(classified_err, "is_project_quota_exhausted", False):
                            logger.warning(
                                f"[ASSISTANT_QUOTA_EXHAUSTED] Dedicated key '{key_name}' has exhausted project quota. "
                                "Advancing to next key."
                            )
                            self.mark_key_cooldown(key_name, duration_seconds=300.0)
                            key_dead = True
                            break
                        # Otherwise model RPM or burst limit: advance to next model on same key
                        continue

                    # 4. Service Unavailable / Transient 5xx / Timeout:
                    if isinstance(classified_err, (AIServiceUnavailableError, AITransientError, AITimeoutError)):
                        # Model-level transient issue: advance to next model in sequence
                        continue

                    # 5. Model Unavailable / Unsupported:
                    if isinstance(classified_err, AIProviderUnavailableError):
                        continue

            if key_dead:
                continue

        # Step 2: Final Fallback -> Existing JobFinder Task Routing Map
        logger.warning(
            "[ASSISTANT_FALLBACK] Dedicated Gemini pool exhausted. "
            "Falling back to existing JobFinder Task Routing Map."
        )

        time_remaining = deadline_time - time.time()
        if time_remaining <= 1.0:
            raise AITimeoutError(
                f"Assistant turn timed out after exhausting dedicated pool ({total_deadline_seconds}s limit)."
            )

        orchestrator = override_orchestrator or AIOrchestrator()
        exec_req = ExecutionRequest(
            task=AITaskType.ASSISTANT_CHAT,
            prompt=prompt,
            system_instruction=system_instruction,
            user_id=user_id,
            temperature=temperature,
            execution_timeout=time_remaining,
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
            total_latency = (time.time() - turn_start_time) * 1000
            attempted_hops.append({
                "tier": "task_routing_map",
                "status": "FAILED",
                "error": str(hub_err),
            })
            raise hub_err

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
        """Dispatch generation to Google GenAI SDK in an async thread pool."""
        if client_factory:
            client = client_factory(api_key)
        else:
            client = genai.Client(api_key=api_key)

        def _blocking_call() -> str:
            config = types.GenerateContentConfig(
                temperature=temperature,
                system_instruction=system_instruction,
            )
            resp = client.models.generate_content(
                model=model_id,
                contents=prompt,
                config=config,
            )
            return resp.text or ""

        return await asyncio.wait_for(asyncio.to_thread(_blocking_call), timeout=timeout)


assistant_fallback_engine = AssistantFallbackEngine()

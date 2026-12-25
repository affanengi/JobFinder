"""Google Gemini Provider Adapter implementing BaseProviderAdapter."""

import asyncio
from collections import OrderedDict
import hashlib
import json
import logging
import random
import threading
from collections.abc import AsyncIterator
from typing import Any, TypeVar
import weakref

import httpx
from google import genai
from google.genai import errors as genai_errors
from google.genai import types
from pydantic import BaseModel, ValidationError

from app.ai.adapters.base import BaseProviderAdapter, SchemaRepairNeededError
from app.ai.errors import (
    AIAuthenticationError,
    AIConfigurationError,
    AIProviderError,
    AIProviderUnavailableError,
    AIRateLimitError,
    AIRequestError,
    AISafetyError,
    AIServiceUnavailableError,
    AITimeoutError,
    AITransientError,
)
from app.ai.hub.crypto import sanitize_text
from app.ai.hub.models import ModelDescriptor
from app.ai.hub.types import AITaskType, CostTier, ModelCapability, ProviderType
from app.core.config import settings

logger = logging.getLogger("jobFinder.ai.gemini_adapter")

T = TypeVar("T", bound=BaseModel)

DEFAULT_CLIENT_POOL_MAX_SIZE = 32

# Per-hop timeout budgets by task type (seconds)
TASK_HOP_TIMEOUT_SECONDS: dict[AITaskType, float] = {
    AITaskType.ASSISTANT_CHAT: 8.0,
    AITaskType.JOB_ANALYSIS: 15.0,
    AITaskType.COMPANY_INTELLIGENCE: 15.0,
    AITaskType.ATS_BULLET_REWRITE: 15.0,
    AITaskType.RESUME_TAILORING: 30.0,
    AITaskType.DUAL_ARTIFACT_GEN: 30.0,
    AITaskType.ATS_SCAN_ANALYSIS: 30.0,
}

# Verified live google-genai 3.3.0 ThinkingConfig compatibility table (2026-12-24 probe).
# Models NOT listed here receive no ThinkingConfig unless explicitly validated.
MODEL_THINKING_SUPPORT: dict[str, dict[str, Any]] = {
    "gemini-3.5-flash-lite": {"supports_budget": False, "supports_level_minimal": True},
    "gemini-3.1-flash-lite": {"supports_budget": True, "supports_level_minimal": True},
    "gemini-3.5-flash": {"supports_budget": True, "supports_level_minimal": True},
    "gemini-3.6-flash": {"supports_budget": True, "supports_level_minimal": True},
    "gemini-3.7-flash": {"supports_budget": True, "supports_level_minimal": False},
    "gemini-3.8-flash": {"supports_budget": True, "supports_level_minimal": False},
}


def get_task_hop_timeout(task: AITaskType | None, requested_timeout: float = 30.0) -> float:
    """Resolve safe bounded per-hop timeout for a task type."""
    if task is not None and task in TASK_HOP_TIMEOUT_SECONDS:
        return max(1.0, min(requested_timeout, TASK_HOP_TIMEOUT_SECONDS[task]))
    return max(1.0, min(requested_timeout, 30.0))


def build_thinking_config(
    model: str,
    thinking_budget: int | None = None,
    thinking_level: str | None = None,
) -> types.ThinkingConfig | None:
    """Build a model-compatible ThinkingConfig per live probe results, or None if unsupported."""
    if thinking_budget is None and thinking_level is None:
        return None
    support = MODEL_THINKING_SUPPORT.get(model)
    if not support or not hasattr(types, "ThinkingConfig"):
        return None

    if thinking_level is not None:
        lvl_upper = thinking_level.upper()
        if lvl_upper == "MINIMAL" and not support.get("supports_level_minimal", False):
            # Fall back to thinking_budget=0 if caller asked for MINIMAL and model supports budget
            if support.get("supports_budget", False):
                return types.ThinkingConfig(thinking_budget=0)
            return None
        if hasattr(types, "ThinkingLevel") and hasattr(types.ThinkingLevel, lvl_upper):
            return types.ThinkingConfig(thinking_level=getattr(types.ThinkingLevel, lvl_upper))
        return None

    if thinking_budget is not None:
        if not support.get("supports_budget", False):
            # gemini-3.5-flash-lite rejects thinking_budget=0 with HTTP 400; use MINIMAL when budget == 0
            if thinking_budget == 0 and support.get("supports_level_minimal", False) and hasattr(types, "ThinkingLevel"):
                return types.ThinkingConfig(thinking_level=types.ThinkingLevel.MINIMAL)
            return None
        return types.ThinkingConfig(thinking_budget=thinking_budget)

    return None


def hash_api_key(api_key: str) -> str:
    """Return SHA-256 hex digest of an API key for safe in-memory pool keying (never logs raw keys)."""
    return hashlib.sha256(api_key.encode("utf-8")).hexdigest()


GOOGLE_MIN_SERVER_DEADLINE_MS = 10000  # Google Gemini API rejects X-Server-Timeout < 10s with HTTP 400


def build_gemini_http_options(timeout_seconds: float) -> types.HttpOptions:
    """Build HttpOptions with real socket timeout (>=10s Google server deadline floor) and disabled SDK retries."""
    socket_timeout = max(1.0, float(timeout_seconds))
    # Google's server rejects manually set deadlines < 10s (400 INVALID_ARGUMENT).
    # Floor the server deadline header at 10000ms while enforcing the exact shorter client socket timeout.
    server_timeout_ms = max(GOOGLE_MIN_SERVER_DEADLINE_MS, round(socket_timeout * 1000))
    opts_kwargs: dict[str, Any] = {
        "timeout": server_timeout_ms,
        "client_args": {"timeout": socket_timeout},
        "async_client_args": {"timeout": socket_timeout},
    }
    if hasattr(types, "HttpRetryOptions"):
        # attempts=1 disables hidden SDK retry loops on 503/429 so AIRouter controls failover immediately
        opts_kwargs["retry_options"] = types.HttpRetryOptions(attempts=1)
    return types.HttpOptions(**opts_kwargs)


_shared_client_pool_lock = threading.Lock()
_shared_client_pool: OrderedDict[tuple[str, int], genai.Client] = OrderedDict()

# Separate loop-keyed pool for client.aio streaming (google-genai aio client raises
# RuntimeError("Event loop is closed") if reused across different asyncio event loops).
_shared_async_client_pool_lock = threading.Lock()
_shared_async_client_pool: OrderedDict[
    tuple[str, int, int], tuple[weakref.ref[asyncio.AbstractEventLoop], genai.Client]
] = OrderedDict()


def _prune_closed_async_clients_locked() -> None:
    """Evict async Gemini client entries whose bound event loop was GC'd or closed."""
    for k, (loop_ref, _) in list(_shared_async_client_pool.items()):
        loop_obj = loop_ref()
        if loop_obj is None or loop_obj.is_closed():
            _shared_async_client_pool.pop(k, None)


def get_pooled_gemini_async_client(
    api_key: str,
    timeout_seconds: float = 30.0,
    max_pool_size: int = DEFAULT_CLIENT_POOL_MAX_SIZE,
) -> genai.Client:
    """Retrieve or create a loop-safe genai.Client keyed by (sha256(api_key), timeout_ms, loop_id)."""
    loop = asyncio.get_running_loop()
    timeout_ms = max(1000, round(timeout_seconds * 1000))
    pool_key = (hash_api_key(api_key), timeout_ms, id(loop))

    with _shared_async_client_pool_lock:
        _prune_closed_async_clients_locked()
        existing = _shared_async_client_pool.get(pool_key)
        if existing is not None and existing[0]() is loop:
            _shared_async_client_pool.move_to_end(pool_key)
            return existing[1]

    # Construct outside the lock to avoid blocking other threads during setup
    new_client = genai.Client(
        api_key=api_key,
        http_options=build_gemini_http_options(timeout_seconds),
    )

    with _shared_async_client_pool_lock:
        _prune_closed_async_clients_locked()
        existing = _shared_async_client_pool.get(pool_key)
        if existing is not None and existing[0]() is loop:
            _shared_async_client_pool.move_to_end(pool_key)
            return existing[1]
        _shared_async_client_pool[pool_key] = (weakref.ref(loop), new_client)
        _shared_async_client_pool.move_to_end(pool_key)
        while len(_shared_async_client_pool) > max_pool_size:
            _shared_async_client_pool.popitem(last=False)
        return new_client


def get_pooled_gemini_client(
    api_key: str,
    timeout_seconds: float = 30.0,
    max_pool_size: int = DEFAULT_CLIENT_POOL_MAX_SIZE,
) -> genai.Client:
    """Retrieve or create a cached genai.Client keyed strictly by (sha256(api_key), timeout_ms)."""
    timeout_ms = max(1000, round(timeout_seconds * 1000))
    pool_key = (hash_api_key(api_key), timeout_ms)
    with _shared_client_pool_lock:
        existing = _shared_client_pool.get(pool_key)
        if existing is not None:
            _shared_client_pool.move_to_end(pool_key)
            return existing

    # Construct outside the lock to avoid blocking other threads during client setup
    new_client = genai.Client(
        api_key=api_key,
        http_options=build_gemini_http_options(timeout_seconds),
    )

    with _shared_client_pool_lock:
        existing = _shared_client_pool.get(pool_key)
        if existing is not None:
            _shared_client_pool.move_to_end(pool_key)
            return existing
        _shared_client_pool[pool_key] = new_client
        _shared_client_pool.move_to_end(pool_key)
        while len(_shared_client_pool) > max_pool_size:
            _shared_client_pool.popitem(last=False)
        return new_client


def clear_gemini_client_pool() -> None:
    """Clear the shared sync and async Gemini client pools (used in tests and shutdown)."""
    with _shared_client_pool_lock:
        _shared_client_pool.clear()
    with _shared_async_client_pool_lock:
        _shared_async_client_pool.clear()

DEFAULT_GENERATION_FALLBACK_CHAIN = [
    "gemini-3.5-flash-lite",  # 500 RPD, 15 RPM - Primary (highest quota & ultra-fast)
    "gemini-3.1-flash-lite",  # 500 RPD, 15 RPM - Secondary (high quota)
    "gemini-3.5-flash",  # 20 RPD
    "gemini-3.8-flash",  # 20 RPD
    "gemini-3.6-flash",  # 20 RPD
    "gemini-3.7-flash",  # 20 RPD
    "gemini-3-flash-preview",
]

DEFAULT_EMBEDDING_MODEL = "gemini-embedding-2"


class GeminiAdapter(BaseProviderAdapter):
    """Provider adapter interfacing with Google GenAI SDK."""

    def __init__(
        self,
        api_key: str | None = None,
        client: genai.Client | None = None,
        embedding_model: str | None = None,
        fallback_to_default_key: bool = True,
    ):
        if api_key is not None:
            self.api_key = api_key or None
        elif fallback_to_default_key:
            self.api_key = settings.GEMINI_API_KEY or None
        else:
            self.api_key = None
        self.embedding_model = embedding_model or DEFAULT_EMBEDDING_MODEL
        self._client = client
        self._pool_lock = threading.Lock()
        self._client_pool: OrderedDict[tuple[str, int], genai.Client] = OrderedDict()
        self._max_pool_size = DEFAULT_CLIENT_POOL_MAX_SIZE
        if self._client is None and self.api_key:
            self._client = get_pooled_gemini_client(self.api_key, timeout_seconds=30.0)

    @property
    def provider_type(self) -> ProviderType:
        return ProviderType.GEMINI

    def get_client(
        self,
        api_key: str | None = None,
        injected_client: genai.Client | None = None,
        timeout: float = 30.0,
    ) -> genai.Client:
        """Resolve client using injected mock, pooled api_key+timeout client, or default."""
        if injected_client is not None:
            return injected_client
        if api_key:
            return get_pooled_gemini_client(api_key, timeout_seconds=timeout, max_pool_size=self._max_pool_size)
        if self._client is not None:
            return self._client
        key = self.api_key
        if not key:
            raise AIAuthenticationError(
                "Gemini API key is not configured. Please set GEMINI_API_KEY in .env."
            )
        self._client = get_pooled_gemini_client(key, timeout_seconds=timeout, max_pool_size=self._max_pool_size)
        return self._client

    def _parse_rate_limit_details(self, error: Exception) -> tuple[bool, float | None, str | None]:
        """Extract structured rate-limit and quota information from provider error.

        Returns:
            (is_project_quota_exhausted, retry_after, quota_metric)
        """
        is_project_exhausted = False
        retry_after: float | None = None
        quota_metric: str | None = None

        raw_details = getattr(error, "details", None)
        if raw_details:
            details_list = raw_details if isinstance(raw_details, (list, tuple)) else [raw_details]
            for item in details_list:
                if isinstance(item, dict):
                    reason = str(item.get("reason", "")).upper()
                    metadata = item.get("metadata", {}) if isinstance(item.get("metadata"), dict) else {}
                    q_metric = metadata.get("quota_metric") or metadata.get("metric", "")
                    if q_metric:
                        quota_metric = str(q_metric)
                    if "QUOTA" in reason and any(term in str(q_metric).lower() for term in ("day", "daily", "project")):
                        is_project_exhausted = True
                elif hasattr(item, "reason"):
                    reason = str(getattr(item, "reason", "")).upper()
                    metadata = getattr(item, "metadata", {}) or {}
                    q_metric = metadata.get("quota_metric", "") if isinstance(metadata, dict) else ""
                    if q_metric:
                        quota_metric = str(q_metric)
                    if "QUOTA" in reason and any(term in str(q_metric).lower() for term in ("day", "daily", "project")):
                        is_project_exhausted = True

        response = getattr(error, "response", None)
        if response is not None:
            headers = getattr(response, "headers", {}) or {}
            ra = headers.get("retry-after") or headers.get("Retry-After")
            if ra:
                try:
                    retry_after = float(ra)
                except (ValueError, TypeError):
                    pass

        return is_project_exhausted, retry_after, quota_metric

    def classify_error(self, error: Exception, model: str) -> AIProviderError:
        """Classify a raw Gemini/Google API error into a typed domain exception."""
        if isinstance(error, AIProviderError):
            return error

        safe_msg = sanitize_text(str(error))
        err_str = safe_msg.lower()

        if (
            "429" in err_str
            or "resource_exhausted" in err_str
            or "quota" in err_str
            or "rate limit" in err_str
            or "too many requests" in err_str
        ):
            is_proj, ra, q_metric = self._parse_rate_limit_details(error)
            return AIRateLimitError(
                f"Rate limit / Quota exceeded on model {model}: {safe_msg}",
                model=model,
                status_code=429,
                is_project_quota_exhausted=is_proj,
                retry_after=ra,
                quota_metric=q_metric,
            )

        if isinstance(error, (genai_errors.ClientError, genai_errors.APIError)):
            code = getattr(error, "code", None) or getattr(error, "status_code", None)
            if code == 401 or "401" in err_str or "unauthenticated" in err_str or "api_key_invalid" in err_str:
                return AIAuthenticationError(
                    f"Invalid API Key for model {model}: {safe_msg}", model=model, status_code=401
                )
            if (
                code == 403
                or "403" in err_str
                or "permission" in err_str
                or "not enabled" in err_str
            ):
                return AIConfigurationError(
                    f"Permission/Billing failure for model {model}: {safe_msg}",
                    model=model,
                    status_code=403,
                )
            if (
                code == 404
                or "404" in err_str
                or "not found" in err_str
                or "no longer available" in err_str
            ):
                return AIServiceUnavailableError(
                    f"Model {model} is not available: {safe_msg}", model=model, status_code=404
                )
            if (
                code == 429
                or "429" in err_str
                or "resource_exhausted" in err_str
                or "quota" in err_str
            ):
                is_proj, ra, q_metric = self._parse_rate_limit_details(error)
                return AIRateLimitError(
                    f"Rate limit / Quota exceeded on model {model}: {safe_msg}",
                    model=model,
                    status_code=429,
                    is_project_quota_exhausted=is_proj,
                    retry_after=ra,
                    quota_metric=q_metric,
                )
            if code == 400 or "400" in err_str:
                return AIRequestError(
                    f"Malformed request to model {model}: {safe_msg}", model=model, status_code=400
                )
            if code in (502, 503) or "503" in err_str or "unavailable" in err_str or "high demand" in err_str:
                return AIServiceUnavailableError(
                    f"High demand/unavailable on model {model}: {safe_msg}",
                    model=model,
                    status_code=code or 503,
                )
            if code == 504 or "504" in err_str or "deadline_exceeded" in err_str or "deadline expired" in err_str:
                return AITimeoutError(
                    f"Request timed out on model {model}: {safe_msg}",
                    model=model,
                )

        if isinstance(error, genai_errors.ServerError):
            code = getattr(error, "code", None) or getattr(error, "status_code", None)
            if (
                code == 503
                or "503" in err_str
                or "unavailable" in err_str
                or "high demand" in err_str
            ):
                return AIServiceUnavailableError(
                    f"High demand/unavailable on model {model}: {safe_msg}",
                    model=model,
                    status_code=503,
                )
            return AITransientError(
                f"Server error on model {model}: {safe_msg}", model=model, status_code=code or 500
            )

        if (
            isinstance(error, (TimeoutError, asyncio.TimeoutError, httpx.TimeoutException))
            or "timeout" in err_str
            or "timed out" in err_str
            or "deadline_exceeded" in err_str
            or "deadline expired" in err_str
        ):
            return AITimeoutError(f"Request timed out on model {model}: {safe_msg}", model=model)

        if "safety" in err_str or "blocked" in err_str:
            return AISafetyError(f"Safety policy refusal on model {model}: {safe_msg}", model=model)

        return AIProviderError(
            f"Unexpected AI provider error on model {model}: {safe_msg}", model=model
        )

    def get_supported_models(self) -> list[ModelDescriptor]:
        """Return catalog of supported Gemini models with capability tags."""
        return [
            ModelDescriptor(
                model_id="gemini-3.5-flash-lite",
                provider=ProviderType.GEMINI,
                display_name="Gemini 3.5 Flash Lite",
                capabilities={
                    ModelCapability.STRUCTURED_OUTPUT,
                    ModelCapability.LONG_CONTEXT,
                    ModelCapability.FAST_INFERENCE,
                },
                context_window=1000000,
                cost_tier=CostTier.FREE,
                default_priority=10,
            ),
            ModelDescriptor(
                model_id="gemini-3.1-flash-lite",
                provider=ProviderType.GEMINI,
                display_name="Gemini 3.1 Flash Lite",
                capabilities={
                    ModelCapability.STRUCTURED_OUTPUT,
                    ModelCapability.LONG_CONTEXT,
                    ModelCapability.FAST_INFERENCE,
                },
                context_window=1000000,
                cost_tier=CostTier.FREE,
                default_priority=20,
            ),
            ModelDescriptor(
                model_id="gemini-3.5-flash",
                provider=ProviderType.GEMINI,
                display_name="Gemini 3.5 Flash",
                capabilities={
                    ModelCapability.STRUCTURED_OUTPUT,
                    ModelCapability.LONG_CONTEXT,
                    ModelCapability.HIGH_REASONING,
                    ModelCapability.FAST_INFERENCE,
                },
                context_window=1000000,
                cost_tier=CostTier.FREE,
                default_priority=30,
            ),
            ModelDescriptor(
                model_id="gemini-3.8-flash",
                provider=ProviderType.GEMINI,
                display_name="Gemini 3.8 Flash",
                capabilities={
                    ModelCapability.STRUCTURED_OUTPUT,
                    ModelCapability.LONG_CONTEXT,
                    ModelCapability.HIGH_REASONING,
                },
                context_window=1000000,
                cost_tier=CostTier.FREE,
                default_priority=40,
            ),
            ModelDescriptor(
                model_id="gemini-3.6-flash",
                provider=ProviderType.GEMINI,
                display_name="Gemini 3.6 Flash",
                capabilities={
                    ModelCapability.STRUCTURED_OUTPUT,
                    ModelCapability.LONG_CONTEXT,
                    ModelCapability.HIGH_REASONING,
                },
                context_window=1000000,
                cost_tier=CostTier.FREE,
                default_priority=50,
            ),
            ModelDescriptor(
                model_id="gemini-3.7-flash",
                provider=ProviderType.GEMINI,
                display_name="Gemini 3.7 Flash",
                capabilities={
                    ModelCapability.STRUCTURED_OUTPUT,
                    ModelCapability.LONG_CONTEXT,
                    ModelCapability.HIGH_REASONING,
                },
                context_window=1000000,
                cost_tier=CostTier.FREE,
                default_priority=60,
            ),
            ModelDescriptor(
                model_id="gemini-3-flash-preview",
                provider=ProviderType.GEMINI,
                display_name="Gemini 3 Flash Preview",
                capabilities={ModelCapability.STRUCTURED_OUTPUT, ModelCapability.LONG_CONTEXT},
                context_window=1000000,
                cost_tier=CostTier.FREE,
                default_priority=70,
            ),
        ]

    async def generate_text(
        self,
        model: str,
        prompt: str,
        system_instruction: str | None = None,
        temperature: float = 0.7,
        timeout: float = 30.0,
        **kwargs,
    ) -> str:
        effective_timeout = max(1.0, float(timeout or 30.0))
        client = self.get_client(
            api_key=kwargs.get("api_key"),
            injected_client=kwargs.get("client"),
            timeout=effective_timeout,
        )
        thinking_cfg = build_thinking_config(
            model=model,
            thinking_budget=kwargs.get("thinking_budget"),
            thinking_level=kwargs.get("thinking_level"),
        )

        def _call() -> str:
            cfg_kwargs: dict[str, Any] = {
                "temperature": temperature,
                "system_instruction": system_instruction,
            }
            if thinking_cfg is not None:
                cfg_kwargs["thinking_config"] = thinking_cfg
            config = types.GenerateContentConfig(**cfg_kwargs)
            response = client.models.generate_content(
                model=model,
                contents=prompt,
                config=config,
            )
            return response.text or ""

        try:
            return await asyncio.wait_for(asyncio.to_thread(_call), timeout=effective_timeout + 1.0)
        except (TimeoutError, httpx.TimeoutException) as te:
            raise AITimeoutError(
                f"Request timed out on model {model} after {effective_timeout}s: {te}",
                model=model,
            ) from te

    def get_async_client(
        self,
        api_key: str | None = None,
        injected_client: genai.Client | None = None,
        timeout: float = 30.0,
    ) -> genai.Client:
        """Resolve loop-safe async streaming client using injected mock, loop-keyed pool, or default key."""
        if injected_client is not None:
            return injected_client
        if api_key:
            return get_pooled_gemini_async_client(
                api_key, timeout_seconds=timeout, max_pool_size=self._max_pool_size
            )
        key = self.api_key
        if not key:
            if self._client is not None:
                return self._client
            raise AIAuthenticationError(
                "Gemini API key is not configured. Please set GEMINI_API_KEY in .env."
            )
        return get_pooled_gemini_async_client(
            key, timeout_seconds=timeout, max_pool_size=self._max_pool_size
        )

    async def generate_text_stream(
        self,
        model: str,
        prompt: str,
        system_instruction: str | None = None,
        temperature: float = 0.7,
        timeout: float = 30.0,
        **kwargs,
    ) -> AsyncIterator[str]:
        """Stream unstructured text deltas using client.aio.models.generate_content_stream."""
        effective_timeout = max(1.0, float(timeout or 30.0))
        client = self.get_async_client(
            api_key=kwargs.get("api_key"),
            injected_client=kwargs.get("client"),
            timeout=effective_timeout,
        )
        thinking_cfg = build_thinking_config(
            model=model,
            thinking_budget=kwargs.get("thinking_budget"),
            thinking_level=kwargs.get("thinking_level"),
        )
        cfg_kwargs: dict[str, Any] = {
            "temperature": temperature,
            "system_instruction": system_instruction,
        }
        if thinking_cfg is not None:
            cfg_kwargs["thinking_config"] = thinking_cfg
        config = types.GenerateContentConfig(**cfg_kwargs)

        stream: Any = None
        try:
            # Wave 2 probe confirmed generate_content_stream is a coroutine returning an AsyncIterator
            stream = await asyncio.wait_for(
                client.aio.models.generate_content_stream(
                    model=model,
                    contents=prompt,
                    config=config,
                ),
                timeout=effective_timeout,
            )
            stream_iter = stream.__aiter__()
            while True:
                try:
                    chunk = await asyncio.wait_for(
                        stream_iter.__anext__(),
                        timeout=effective_timeout,
                    )
                except StopAsyncIteration:
                    break
                text_delta = getattr(chunk, "text", None)
                if text_delta:
                    yield text_delta
        except (TimeoutError, httpx.TimeoutException) as te:
            raise AITimeoutError(
                f"Stream timed out on model {model} after {effective_timeout}s: {te}",
                model=model,
            ) from te
        finally:
            if stream is not None:
                close_fn = getattr(stream, "aclose", None)
                if callable(close_fn):
                    try:
                        await close_fn()
                    except Exception:
                        pass

    async def aclose(self) -> None:
        """Prune closed-loop async Gemini clients on shutdown."""
        with _shared_async_client_pool_lock:
            _prune_closed_async_clients_locked()

    async def generate_structured(
        self,
        model: str,
        prompt: str,
        schema: type[T],
        system_instruction: str | None = None,
        temperature: float = 0.1,
        timeout: float = 30.0,
        **kwargs,
    ) -> tuple[str, T]:
        effective_timeout = max(1.0, float(timeout or 30.0))
        client = self.get_client(
            api_key=kwargs.get("api_key"),
            injected_client=kwargs.get("client"),
            timeout=effective_timeout,
        )
        thinking_cfg = build_thinking_config(
            model=model,
            thinking_budget=kwargs.get("thinking_budget"),
            thinking_level=kwargs.get("thinking_level"),
        )

        def _call() -> str:
            cfg_kwargs: dict[str, Any] = {
                "temperature": temperature,
                "system_instruction": system_instruction,
                "response_mime_type": "application/json",
                "response_schema": schema,
            }
            if thinking_cfg is not None:
                cfg_kwargs["thinking_config"] = thinking_cfg
            config = types.GenerateContentConfig(**cfg_kwargs)
            response = client.models.generate_content(
                model=model,
                contents=prompt,
                config=config,
            )
            return response.text or "{}"

        try:
            raw_json = await asyncio.wait_for(asyncio.to_thread(_call), timeout=effective_timeout + 1.0)
        except (TimeoutError, httpx.TimeoutException) as te:
            raise AITimeoutError(
                f"Request timed out on model {model} after {effective_timeout}s: {te}",
                model=model,
            ) from te
        try:
            parsed = json.loads(raw_json)
            validated = schema.model_validate(parsed)
            return raw_json, validated
        except (json.JSONDecodeError, ValidationError) as validation_err:
            raise SchemaRepairNeededError(
                f"Structured validation failed: {validation_err}",
                raw_output=raw_json,
                original_error=validation_err,
            ) from validation_err

    async def embed(
        self,
        text: str,
        model: str | None = None,
        max_retries: int = 1,
        base_delay_seconds: float = 0.5,
        **kwargs,
    ) -> list[float]:
        """Generate vector embedding using gemini-embedding-2 with backoff and retry."""
        target_model = model or self.embedding_model
        client = kwargs.get("client") or self.get_client(kwargs.get("api_key"))

        for attempt in range(max_retries + 1):
            try:

                def _call_embed() -> list[float]:
                    res = client.models.embed_content(
                        model=target_model,
                        contents=text,
                    )
                    if (
                        hasattr(res, "embedding")
                        and res.embedding
                        and res.embedding.values is not None
                    ):
                        return list(res.embedding.values)
                    if (
                        hasattr(res, "embeddings")
                        and res.embeddings
                        and res.embeddings[0].values is not None
                    ):
                        return list(res.embeddings[0].values)
                    raise AIProviderError("Invalid embedding response format from Gemini.")

                return await asyncio.to_thread(_call_embed)
            except Exception as raw_e:
                classified_err = self.classify_error(raw_e, target_model)

                if attempt >= max_retries:
                    logger.error(
                        f"[AI_EMBEDDING_ERROR] Failed to generate embedding on {target_model}: {classified_err}"
                    )
                    raise classified_err from raw_e

                delay = base_delay_seconds * (2**attempt) + random.uniform(0.1, 0.3)
                logger.warning(
                    f"[AI_EMBEDDING_RETRY] {target_model} transient error. Retrying in {delay:.2f}s..."
                )
                await asyncio.sleep(delay)

        raise AIProviderUnavailableError(f"Embedding model {target_model} failed after retries.")

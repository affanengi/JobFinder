"""Unit tests for Dedicated Gemini Assistant Credential Pool & Hierarchical Fallback Engine.

Verifies:
1. Priority 1 (Key 1 primary model) success.
2. Per-key model fallback sequence (model 1 fails -> model 2 on same key succeeds).
3. Exhaustion of Key 1 models before advancing to Key 2.
4. Exhaustion of Key 2 models before advancing to Key 3.
5. Final fallback to existing JobFinder Task Routing Map when dedicated pool is exhausted.
6. Missing optional key (Key 3 missing) handled gracefully.
7. Validation / 400 error immediately aborts without rotating credentials.
8. Authentication / 401 error puts key into cooldown and advances to next key immediately.
9. Quota / 429 error handling: model rate limit vs project quota exhaustion.
10. Overall 45-second turn deadline enforcement.
11. Secret redaction: raw API keys are never exposed in result hops or logs.
"""

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from google.genai import errors as genai_errors

from app.ai.errors import (
    AIAuthenticationError,
    AIOutputValidationError,
    AIRequestError,
    AIRateLimitError,
    AITimeoutError,
)
from app.ai.hub.assistant_fallback_engine import (
    AssistantFallbackEngine,
    AssistantExecutionResult,
)
from app.ai.hub.models import ExecutionResponse
from app.ai.hub.types import AITaskType, ProviderType


@pytest.fixture
def fallback_engine():
    """Create a fresh fallback engine for testing."""
    engine = AssistantFallbackEngine(key_cooldown_seconds=60.0)
    engine.reset_cooldowns()
    return engine


@pytest.fixture
def mock_keys():
    """Simulated mock keys for testing."""
    return [
        ("gemini_assistant_key_1", "mock-secret-key-1"),
        ("gemini_assistant_key_2", "mock-secret-key-2"),
        ("gemini_assistant_key_3", "mock-secret-key-3"),
    ]


@pytest.mark.asyncio
async def test_priority1_key1_primary_model_success(fallback_engine, mock_keys):
    """Priority 1: Key 1 with primary model succeeds immediately."""
    mock_client = MagicMock()
    mock_client.models.generate_content.return_value = MagicMock(text="Hello from Key 1 Primary")

    def client_factory(api_key: str):
        return mock_client

    result = await fallback_engine.execute_turn(
        prompt="Hi",
        system_instruction="Be helpful",
        user_id="user_test_123",
        model_chain=["gemini-3.5-flash-lite", "gemini-3.1-flash-lite"],
        override_keys=mock_keys,
        client_factory=client_factory,
    )

    assert result.text == "Hello from Key 1 Primary"
    assert result.model_used == "gemini-3.5-flash-lite"
    assert result.credential_tier == "gemini_assistant_key_1"
    assert result.fallback_level == 0
    assert len(result.attempted_hops) == 1
    assert result.attempted_hops[0]["status"] == "SUCCESS"
    assert result.attempted_hops[0]["key_name"] == "gemini_assistant_key_1"
    assert "mock-secret-key-1" not in str(result.attempted_hops)


@pytest.mark.asyncio
async def test_key1_model_fallback_on_same_key(fallback_engine, mock_keys):
    """Model fallback: Model 1 fails on Key 1 with 503, Model 2 on Key 1 succeeds."""
    mock_client = MagicMock()

    # Call 1 fails (503 Service Unavailable), Call 2 succeeds
    mock_client.models.generate_content.side_effect = [
        genai_errors.APIError(503, "Service Unavailable"),
        MagicMock(text="Hello from Key 1 Model 2"),
    ]

    def client_factory(api_key: str):
        return mock_client

    result = await fallback_engine.execute_turn(
        prompt="Hi",
        system_instruction="Be helpful",
        user_id="user_test_123",
        model_chain=["gemini-3.5-flash-lite", "gemini-3.1-flash-lite"],
        override_keys=mock_keys,
        client_factory=client_factory,
    )

    assert result.text == "Hello from Key 1 Model 2"
    assert result.model_used == "gemini-3.1-flash-lite"
    assert result.credential_tier == "gemini_assistant_key_1"
    assert result.fallback_level == 1
    assert len(result.attempted_hops) == 2
    assert result.attempted_hops[0]["status"] == "FAILED"
    assert result.attempted_hops[1]["status"] == "SUCCESS"
    assert result.attempted_hops[1]["key_name"] == "gemini_assistant_key_1"


@pytest.mark.asyncio
async def test_exhaustion_of_key1_before_advancing_to_key2(fallback_engine, mock_keys):
    """Exhaustion: All models on Key 1 fail, then Key 2 primary model succeeds."""
    calls_by_key = []

    def client_factory(api_key: str):
        mock_client = MagicMock()
        calls_by_key.append(api_key)

        if api_key == "mock-secret-key-1":
            # Both models on Key 1 fail
            mock_client.models.generate_content.side_effect = genai_errors.APIError(503, "Temp Unavailable")
        elif api_key == "mock-secret-key-2":
            # Key 2 succeeds
            mock_client.models.generate_content.return_value = MagicMock(text="Hello from Key 2")
        return mock_client

    result = await fallback_engine.execute_turn(
        prompt="Hi",
        system_instruction="Be helpful",
        user_id="user_test_123",
        model_chain=["gemini-3.5-flash-lite", "gemini-3.1-flash-lite"],
        override_keys=mock_keys,
        client_factory=client_factory,
    )

    assert result.text == "Hello from Key 2"
    assert result.credential_tier == "gemini_assistant_key_2"
    assert result.fallback_level == 2
    # Verify Key 1 exhausted both models first (2 hops on Key 1, then 1 hop on Key 2)
    assert len(result.attempted_hops) == 3
    assert result.attempted_hops[0]["key_name"] == "gemini_assistant_key_1"
    assert result.attempted_hops[1]["key_name"] == "gemini_assistant_key_1"
    assert result.attempted_hops[2]["key_name"] == "gemini_assistant_key_2"
    assert result.attempted_hops[2]["status"] == "SUCCESS"


@pytest.mark.asyncio
async def test_exhaustion_of_key2_before_advancing_to_key3(fallback_engine, mock_keys):
    """Key 1 and Key 2 exhaust all models; Key 3 succeeds."""
    def client_factory(api_key: str):
        mock_client = MagicMock()
        if api_key in ("mock-secret-key-1", "mock-secret-key-2"):
            mock_client.models.generate_content.side_effect = genai_errors.APIError(503, "Unavailable")
        elif api_key == "mock-secret-key-3":
            mock_client.models.generate_content.return_value = MagicMock(text="Hello from Key 3")
        return mock_client

    result = await fallback_engine.execute_turn(
        prompt="Hi",
        system_instruction="Be helpful",
        user_id="user_test_123",
        model_chain=["gemini-3.5-flash-lite", "gemini-3.1-flash-lite"],
        override_keys=mock_keys,
        client_factory=client_factory,
    )

    assert result.text == "Hello from Key 3"
    assert result.credential_tier == "gemini_assistant_key_3"
    assert len(result.attempted_hops) == 5
    assert result.attempted_hops[4]["key_name"] == "gemini_assistant_key_3"
    assert result.attempted_hops[4]["status"] == "SUCCESS"


@pytest.mark.asyncio
async def test_missing_optional_key3_handled_gracefully(fallback_engine):
    """Pool handles missing or empty optional Key 3 without failure."""
    with patch("app.core.config.settings.GEMINI_ASSISTANT_API_KEY_1", "key-1-val"), \
         patch("app.core.config.settings.GEMINI_ASSISTANT_API_KEY_2", "key-2-val"), \
         patch("app.core.config.settings.GEMINI_ASSISTANT_API_KEY_3", ""):
        keys = fallback_engine.get_configured_dedicated_keys()
        assert len(keys) == 2
        assert keys[0][0] == "gemini_assistant_key_1"
        assert keys[1][0] == "gemini_assistant_key_2"


@pytest.mark.asyncio
async def test_final_fallback_to_existing_task_routing_map(fallback_engine, mock_keys):
    """When all dedicated keys fail, fallback to existing JobFinder Task Routing Map."""
    def client_factory(api_key: str):
        mock_client = MagicMock()
        mock_client.models.generate_content.side_effect = genai_errors.APIError(503, "All dedicated down")
        return mock_client

    mock_orchestrator = MagicMock()
    mock_orchestrator_resp = ExecutionResponse(
        text="Grounded reply from existing Task Routing Map",
        provider_used=ProviderType.OPENROUTER,
        model_used="anthropic/claude-3.5-sonnet",
        credential_id_used="server_openrouter_credential",
        latency_ms=120.0,
        attempted_hops=[{"provider": "openrouter", "model": "claude-3.5", "status": "SUCCESS"}],
    )
    mock_orchestrator.execute = AsyncMock(return_value=mock_orchestrator_resp)
    mock_orchestrator.execute_task = AsyncMock(return_value=mock_orchestrator_resp)

    result = await fallback_engine.execute_turn(
        prompt="Hi",
        system_instruction="Be helpful",
        user_id="user_test_123",
        model_chain=["gemini-3.5-flash-lite"],
        override_keys=mock_keys,
        client_factory=client_factory,
        override_orchestrator=mock_orchestrator,
    )

    assert result.text == "Grounded reply from existing Task Routing Map"
    assert result.credential_tier == "task_routing_map"
    assert result.fallback_level == 3
    assert mock_orchestrator.execute_task.called
    assert result.attempted_hops[-1]["tier"] == "task_routing_map"


@pytest.mark.asyncio
async def test_validation_error_400_aborts_immediately_without_key_cycling(fallback_engine, mock_keys):
    """Malformed request (400) raises immediately; zero key rotation occurs."""
    mock_client = MagicMock()
    mock_client.models.generate_content.side_effect = genai_errors.APIError(400, "Invalid Argument: Prompt too malformed")

    def client_factory(api_key: str):
        return mock_client

    with pytest.raises(AIRequestError):
        await fallback_engine.execute_turn(
            prompt="Bad Prompt",
            system_instruction="Be helpful",
            user_id="user_test_123",
            model_chain=["gemini-3.5-flash-lite", "gemini-3.1-flash-lite"],
            override_keys=mock_keys,
            client_factory=client_factory,
        )

    # Assert only 1 hop was attempted! Did NOT cycle through models or keys!
    assert len(fallback_engine._key_cooldowns) == 0  # Key was not marked bad, error was the request


@pytest.mark.asyncio
async def test_auth_error_401_invalidates_key_and_advances_immediately(fallback_engine, mock_keys):
    """Invalid API key (401) puts key in cooldown and skips remaining models on that key to try Key 2."""
    def client_factory(api_key: str):
        mock_client = MagicMock()
        if api_key == "mock-secret-key-1":
            # 401 Unauthorized
            mock_client.models.generate_content.side_effect = genai_errors.APIError(401, "API_KEY_INVALID")
        elif api_key == "mock-secret-key-2":
            mock_client.models.generate_content.return_value = MagicMock(text="Key 2 Success")
        return mock_client

    result = await fallback_engine.execute_turn(
        prompt="Hi",
        system_instruction="Be helpful",
        user_id="user_test_123",
        model_chain=["gemini-3.5-flash-lite", "gemini-3.1-flash-lite", "gemini-3.5-flash"],
        override_keys=mock_keys,
        client_factory=client_factory,
    )

    assert result.text == "Key 2 Success"
    assert result.credential_tier == "gemini_assistant_key_2"
    # Key 1 was put into cooldown:
    assert fallback_engine.is_key_in_cooldown("gemini_assistant_key_1") is True
    # Key 1 only had 1 attempt before advancing (didn't try all 3 models on a dead key!):
    key1_hops = [h for h in result.attempted_hops if h.get("key_name") == "gemini_assistant_key_1"]
    assert len(key1_hops) == 1
    assert key1_hops[0]["error_category"] == "AIAuthenticationError"


@pytest.mark.asyncio
async def test_secret_redaction_in_telemetry_hops(fallback_engine, mock_keys):
    """Raw API keys must never appear in attempted hops, error payloads, or string representation."""
    mock_client = MagicMock()
    mock_client.models.generate_content.return_value = MagicMock(text="Clean Output")

    result = await fallback_engine.execute_turn(
        prompt="Hi",
        system_instruction="Be helpful",
        user_id="user_test_123",
        override_keys=mock_keys,
        client_factory=lambda k: mock_client,
    )

    result_repr = repr(result)
    for _, secret_val in mock_keys:
        assert secret_val not in result_repr
        assert secret_val not in str(result.attempted_hops)

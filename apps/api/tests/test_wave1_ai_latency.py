"""Targeted Wave 1 tests for P0 AI latency fixes (WS-A A.1-A.3 + WS-B B.1, B.2, B.3, B.5, B.7)."""

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import threading
import time
from unittest.mock import AsyncMock, MagicMock, patch

from google import genai
from google.genai import errors as genai_errors
from google.genai import types
import httpx
import pytest

from app.ai.adapters.gemini_adapter import (
    GeminiAdapter,
    build_gemini_http_options,
    build_thinking_config,
    clear_gemini_client_pool,
    get_pooled_gemini_client,
    hash_api_key,
    _shared_client_pool,
)
from app.ai.adapters.groq_adapter import GroqAdapter
from app.ai.adapters.openrouter_adapter import OpenRouterAdapter
from app.ai.errors import AITimeoutError
from app.ai.hub.assistant_fallback_engine import (
    ASSISTANT_HEDGE_DELAY_SECONDS,
    ASSISTANT_DEFAULT_TURN_DEADLINE_SECONDS,
    ASSISTANT_PER_HOP_TIMEOUT_SECONDS,
    AssistantFallbackEngine,
)
from app.ai.hub.models import (
    ExecutionRequest,
    ProjectScope,
    UserAIProfile,
    UserCredential,
)
from app.ai.hub.orchestrator import AIOrchestrator, ai_orchestrator
from app.ai.hub.router import AIRouter, TASK_REQUIREMENTS_MAP
from app.ai.hub.types import (
    AITaskType,
    CostPolicy,
    CredentialHealth,
    CredentialTier,
    ModelCapability,
    ProviderType,
    ScopeType,
)


def _make_cred(cid: str, provider: ProviderType = ProviderType.GEMINI, secret: str = "dummy-secret") -> UserCredential:
    return UserCredential(
        id=cid,
        user_id="user_wave1",
        provider=provider,
        friendly_name=f"Key {cid}",
        encrypted_api_key="enc_dummy",
        masked_key="dum•••ret",
        decrypted_key=secret,
        project_scope=ProjectScope(
            scope_id=f"scope_{cid}",
            scope_type=ScopeType.UNVERIFIED_UNIQUE,
            verified=False,
        ),
        cost_tier=CredentialTier.FREE_TIER,
        is_active=True,
        health_status=CredentialHealth.HEALTHY,
    )


def _mock_api_error(code: int, message: str) -> genai_errors.APIError:
    return genai_errors.APIError(code, {"error": {"code": code, "message": message}})


class _SlowHandler(BaseHTTPRequestHandler):
    release_event = threading.Event()
    active_requests = 0
    counter_lock = threading.Lock()

    def do_POST(self):
        with _SlowHandler.counter_lock:
            _SlowHandler.active_requests += 1
        try:
            # Wait up to 8s unless test releases early
            _SlowHandler.release_event.wait(timeout=8.0)
            self.send_response(200)
            self.end_headers()
        except BrokenPipeError:
            pass
        finally:
            with _SlowHandler.counter_lock:
                _SlowHandler.active_requests -= 1

    def log_message(self, format, *args):
        return


@pytest.mark.asyncio
async def test_gemini_timeout_enforcement():
    """Slow HTTP endpoint must be interrupted at the SDK/HTTP layer within timeout + 1.5s without hanging."""
    _SlowHandler.release_event.clear()
    server = ThreadingHTTPServer(("127.0.0.1", 0), _SlowHandler)
    port = server.server_address[1]
    srv_thread = threading.Thread(target=server.serve_forever, daemon=True)
    srv_thread.start()

    try:
        http_opts = build_gemini_http_options(timeout_seconds=1.5)
        assert http_opts.timeout == 10000  # Google API minimum allowed X-Server-Timeout floor
        assert http_opts.client_args == {"timeout": 1.5}  # Exact client socket timeout enforced
        if hasattr(types, "HttpRetryOptions"):
            assert http_opts.retry_options is not None
            assert http_opts.retry_options.attempts == 1

        slow_client = genai.Client(
            api_key="test-key-timeout-check",
            http_options=types.HttpOptions(
                base_url=f"http://127.0.0.1:{port}",
                timeout=10000,
                client_args={"timeout": 1.5},
                retry_options=types.HttpRetryOptions(attempts=1) if hasattr(types, "HttpRetryOptions") else None,
            ),
        )
        adapter = GeminiAdapter(api_key="test-key-timeout-check", client=slow_client)

        t0 = time.monotonic()
        with pytest.raises(AITimeoutError):
            await adapter.generate_text(
                model="gemini-3.5-flash-lite",
                prompt="hello",
                timeout=1.5,
                client=slow_client,
            )
        elapsed = time.monotonic() - t0
        assert elapsed <= 3.0, f"Expected timeout <= 3.0s, took {elapsed:.2f}s"

        # Verify failover works cleanly via orchestrator when first hop times out
        healthy_client = MagicMock()
        healthy_client.models.generate_content.return_value = MagicMock(text="Recovered!")
        orch = AIOrchestrator()
        gemini_adapter = orch.get_adapter(ProviderType.GEMINI)
        assert gemini_adapter is not None
        with patch.object(
            gemini_adapter,
            "generate_text",
            new=AsyncMock(side_effect=[AITimeoutError("timed out", model="m1"), "Recovered!"]),
        ):
            req = ExecutionRequest(
                task=AITaskType.ASSISTANT_CHAT,
                user_id="user_wave1",
                prompt="hi",
                execution_timeout=8.0,
            )
            resp = await orch.execute(req, explicit_model_chain=["gemini-3.5-flash-lite", "gemini-3.1-flash-lite"])
            assert resp.text == "Recovered!"
            assert resp.model_used == "gemini-3.1-flash-lite"
    finally:
        _SlowHandler.release_event.set()
        server.shutdown()
        server.server_close()


def test_flash_lite_eligible_for_assistant_chat():
    """ASSISTANT_CHAT and REPLY_INTENT_CLASSIFICATION must not be locked out by HIGH_REASONING."""
    assert ModelCapability.HIGH_REASONING not in TASK_REQUIREMENTS_MAP[AITaskType.ASSISTANT_CHAT].required_capabilities
    assert ModelCapability.HIGH_REASONING not in TASK_REQUIREMENTS_MAP[AITaskType.REPLY_INTENT_CLASSIFICATION].required_capabilities

    router = AIRouter()
    gemini_adapter = GeminiAdapter(fallback_to_default_key=False)
    profile = UserAIProfile(
        user_id="user_wave1",
        cost_policy=CostPolicy.FREE_ONLY,
        allow_paid_fallback=False,
        credentials=[_make_cred("cred_1", ProviderType.GEMINI, "fake-key-1")],
        task_routing={"assistant_chat": "cred_1"},
    )
    req = ExecutionRequest(
        task=AITaskType.ASSISTANT_CHAT,
        user_id="user_wave1",
        prompt="Hi, how are you?",
    )
    candidates = router.resolve_candidates(
        request=req,
        profile=profile,
        registered_adapters={ProviderType.GEMINI: gemini_adapter},
    )
    assert len(candidates) >= 2
    assert candidates[0].model_id == "gemini-3.5-flash-lite"
    assert candidates[1].model_id == "gemini-3.1-flash-lite"

    # Also validate probed ThinkingConfig mapping (prevents 400 errors!)
    cfg_35_lite = build_thinking_config("gemini-3.5-flash-lite", thinking_budget=0)
    assert cfg_35_lite is not None
    assert cfg_35_lite.thinking_budget is None
    assert cfg_35_lite.thinking_level == types.ThinkingLevel.MINIMAL

    cfg_31_lite = build_thinking_config("gemini-3.1-flash-lite", thinking_budget=0)
    assert cfg_31_lite is not None
    assert cfg_31_lite.thinking_budget == 0

    cfg_37 = build_thinking_config("gemini-3.7-flash", thinking_level="MINIMAL")
    assert cfg_37 is not None
    assert cfg_37.thinking_budget == 0
    assert cfg_37.thinking_level is None


@pytest.mark.asyncio
async def test_cooldown_persists_across_turns():
    """503 on turn 1 places (user, cred, model) into singleton HealthRegistry cooldown; turn 2 skips it."""
    ai_orchestrator.health_registry.reset_user("user_cooldown_test")
    engine = AssistantFallbackEngine()
    engine.reset_cooldowns()

    calls = []

    def make_client(api_key: str):
        client = MagicMock()

        def gen_content(model, contents, config):
            calls.append(model)
            if model == "gemini-3.5-flash-lite":
                raise _mock_api_error(503, "High demand")
            return MagicMock(text="Fast backup OK")

        client.models.generate_content.side_effect = gen_content
        return client

    keys = [("gemini_assistant_key_1", "dummy-key-cd-1")]
    res1 = await engine.execute_turn(
        prompt="Hi",
        system_instruction="Be helpful",
        user_id="user_cooldown_test",
        model_chain=["gemini-3.5-flash-lite", "gemini-3.1-flash-lite"],
        override_keys=keys,
        client_factory=make_client,
    )
    assert res1.model_used == "gemini-3.1-flash-lite"
    assert calls == ["gemini-3.5-flash-lite", "gemini-3.1-flash-lite"]
    assert ai_orchestrator.health_registry.is_model_in_cooldown(
        "user_cooldown_test", "server_gemini_assistant_key_1", "gemini-3.5-flash-lite"
    )

    calls.clear()
    res2 = await engine.execute_turn(
        prompt="Hi again",
        system_instruction="Be helpful",
        user_id="user_cooldown_test",
        model_chain=["gemini-3.5-flash-lite", "gemini-3.1-flash-lite"],
        override_keys=keys,
        client_factory=make_client,
    )
    assert res2.model_used == "gemini-3.1-flash-lite"
    assert calls == ["gemini-3.1-flash-lite"], f"Expected 3.5-flash-lite to be skipped, got {calls}"
    ai_orchestrator.health_registry.reset_user("user_cooldown_test")


@pytest.mark.asyncio
async def test_granular_auth_and_forbidden_failover():
    """401 on cred_1 fails over to cred_2; model-specific 403 benches ONLY that model and keeps cred healthy."""
    orch = AIOrchestrator()
    gemini_adapter = orch.get_adapter(ProviderType.GEMINI)
    assert gemini_adapter is not None

    # Case 1: 401 on cred_1 -> fails over cleanly to cred_2
    async def mock_gen_401(model, prompt, system_instruction=None, temperature=0.7, timeout=30.0, **kwargs):
        if kwargs.get("api_key") == "bad-secret-1":
            raise _mock_api_error(401, "API_KEY_INVALID")
        return "Success from cred_2"

    profile = UserAIProfile(
        user_id="user_auth_failover",
        cost_policy=CostPolicy.FREE_ONLY,
        allow_paid_fallback=False,
        credentials=[
            _make_cred("cred_1", ProviderType.GEMINI, "bad-secret-1"),
            _make_cred("cred_2", ProviderType.GEMINI, "good-secret-2"),
        ],
        task_routing={"assistant_chat": "cred_1"},
    )
    req = ExecutionRequest(
        task=AITaskType.ASSISTANT_CHAT,
        user_id="user_auth_failover",
        prompt="hello",
        abort_on_auth_error=False,
    )
    with patch.object(gemini_adapter, "generate_text", new=AsyncMock(side_effect=mock_gen_401)):
        resp = await orch.execute(req, profile=profile)
        assert resp.text == "Success from cred_2"
        assert resp.credential_id_used == "cred_2"
        assert orch.health_registry.get_credential_health("user_auth_failover", "cred_1") == CredentialHealth.INVALID_KEY

    # Case 2: 403 on model A only -> benches model A, keeps cred_a healthy for model B
    orch2 = AIOrchestrator()
    gemini_adapter2 = orch2.get_adapter(ProviderType.GEMINI)
    assert gemini_adapter2 is not None

    async def mock_gen_403(model, prompt, system_instruction=None, temperature=0.7, timeout=30.0, **kwargs):
        if model == "gemini-3.5-flash-lite":
            raise _mock_api_error(403, "Model access forbidden")
        return "Model B OK"

    profile2 = UserAIProfile(
        user_id="user_403_model",
        cost_policy=CostPolicy.FREE_ONLY,
        allow_paid_fallback=False,
        credentials=[_make_cred("cred_a", ProviderType.GEMINI, "secret-a")],
        task_routing={"assistant_chat": "cred_a"},
    )
    req2 = ExecutionRequest(
        task=AITaskType.ASSISTANT_CHAT,
        user_id="user_403_model",
        prompt="hello",
        abort_on_auth_error=False,
    )
    with patch.object(gemini_adapter2, "generate_text", new=AsyncMock(side_effect=mock_gen_403)):
        resp2 = await orch2.execute(req2, profile=profile2)
        assert resp2.text == "Model B OK"
        assert resp2.credential_id_used == "cred_a"
        assert resp2.model_used == "gemini-3.1-flash-lite"
        assert orch2.health_registry.is_credential_healthy("user_403_model", "cred_a") is True
        assert orch2.health_registry.is_model_in_cooldown("user_403_model", "cred_a", "gemini-3.5-flash-lite") is True


@pytest.mark.asyncio
async def test_single_telemetry_record_per_turn():
    """Priority-route success must emit EXACTLY 1 telemetry record (no duplicate)."""
    from app.ai.hub.crypto import encrypt_api_key
    from app.db.repositories.ai_telemetry_repo import ai_telemetry_repo

    recorded_records = []

    def capture_record(user_id, record):
        recorded_records.append((user_id, record))
        return record

    fake_settings = {
        "costPolicy": "FREE_ONLY",
        "allowPaidFallback": False,
        "allowAssistantCrossProviderFallback": True,
        "taskRouting": {"assistant_chat": "cred_pref_1"},
    }
    fake_creds = [
        {
            "credentialId": "cred_pref_1",
            "provider": "gemini",
            "friendlyName": "Primary Chat Key",
            "encryptedApiKey": encrypt_api_key("mock-user-key-telemetry-1"),
            "maskedApiKey": "mock•••y-1",
            "costTier": "FREE_TIER",
            "enabled": True,
            "projectScope": {"scope_id": "s1", "scope_type": "UNVERIFIED_UNIQUE", "verified": False},
        }
    ]

    orch = AIOrchestrator()
    gemini_adapter = orch.get_adapter(ProviderType.GEMINI)
    assert gemini_adapter is not None

    engine = AssistantFallbackEngine()
    with (
        patch("app.db.repositories.ai_credential_repo.ai_credential_repo.get_settings", return_value=fake_settings),
        patch("app.db.repositories.ai_credential_repo.ai_credential_repo.list_credentials", return_value=fake_creds),
        patch.object(gemini_adapter, "generate_text", new=AsyncMock(return_value="Single telemetry OK")),
        patch.object(ai_telemetry_repo, "record_execution", side_effect=capture_record),
    ):
        res = await engine.execute_turn(
            prompt="Hi",
            system_instruction="Be helpful",
            user_id="user_single_tel",
            override_orchestrator=orch,
            operation_id="op_test_single",
        )

    assert res.text == "Single telemetry OK"
    assert len(recorded_records) == 1, f"Expected exactly 1 telemetry record, got {len(recorded_records)}"
    assert recorded_records[0][1]["operationId"] == "op_test_single"
    assert "mock-user-key-telemetry-1" not in str(recorded_records)


@pytest.mark.asyncio
async def test_client_pool_and_secret_hygiene():
    """Bounded LRU eviction works, Groq/OpenRouter reuse pooled httpx clients, and raw keys never leak."""
    clear_gemini_client_pool()
    assert ASSISTANT_HEDGE_DELAY_SECONDS == 0.0
    assert ASSISTANT_PER_HOP_TIMEOUT_SECONDS == 8.0
    assert ASSISTANT_DEFAULT_TURN_DEADLINE_SECONDS == 25.0

    raw_keys = [f"very-secret-key-{i}" for i in range(4)]
    clients = [get_pooled_gemini_client(k, timeout_seconds=8.0, max_pool_size=2) for k in raw_keys]
    assert len(_shared_client_pool) == 2

    # Ensure raw API keys NEVER appear in pool keys
    pool_keys_str = str(list(_shared_client_pool.keys()))
    for rk in raw_keys:
        assert rk not in pool_keys_str
    # Only the 2 most recently used keys remain
    assert (hash_api_key(raw_keys[2]), 8000) in _shared_client_pool
    assert (hash_api_key(raw_keys[3]), 8000) in _shared_client_pool
    assert clients[2] is get_pooled_gemini_client(raw_keys[2], timeout_seconds=8.0, max_pool_size=2)
    clear_gemini_client_pool()

    # Groq & OpenRouter reuse pooled httpx.AsyncClient across requests and close cleanly
    groq = GroqAdapter(api_key="gsk_fake_test_key")
    orouter = OpenRouterAdapter(api_key="or_fake_test_key")
    mock_resp = MagicMock()
    mock_resp.raise_for_status.return_value = None
    mock_resp.json.return_value = {"choices": [{"message": {"content": "ok"}}]}

    c1 = groq._get_http_client()
    c2 = groq._get_http_client()
    assert c1 is c2
    assert isinstance(c1, httpx.AsyncClient)

    with patch.object(c1, "post", new=AsyncMock(return_value=mock_resp)) as mock_post:
        await groq.generate_text(model="openai/gpt-oss-20b", prompt="hi", timeout=8.0)
        await groq.generate_text(model="openai/gpt-oss-20b", prompt="hi again", timeout=8.0)
        assert mock_post.call_count == 2

    await groq.aclose()
    assert c1.is_closed

    oc1 = orouter._get_http_client()
    oc2 = orouter._get_http_client()
    assert oc1 is oc2
    await orouter.aclose()
    assert oc1.is_closed

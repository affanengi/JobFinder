"""Wave 2 Tests: SSE Streaming, Compact Greetings, Tool-Call Buffering & Telemetry."""

import asyncio
from collections.abc import AsyncIterator
import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from typing import TypeVar

from fastapi.testclient import TestClient
import httpx
from pydantic import BaseModel
import pytest

T = TypeVar("T", bound=BaseModel)

from app.ai.adapters.base import BaseProviderAdapter
from app.ai.adapters.gemini_adapter import (
    clear_gemini_client_pool,
    get_pooled_gemini_async_client,
)
from app.ai.adapters.groq_adapter import GroqAdapter
from app.ai.adapters.openrouter_adapter import OpenRouterAdapter
from app.ai.errors import AIServiceUnavailableError
from app.ai.hub.assistant_fallback_engine import AssistantFallbackEngine
from app.ai.hub.models import ExecutionRequest, ModelDescriptor, UserAIProfile, UserCredential, ProjectScope
from app.ai.hub.orchestrator import AIOrchestrator, HealthRegistry
from app.ai.hub.types import (
    AITaskType,
    CostPolicy,
    CostTier,
    CredentialTier,
    ModelCapability,
    ProviderType,
    ScopeType,
)
from app.main import app
from app.schemas.assistant import AssistantChatRequest, ContextChipData
from app.services.assistant_context_service import (
    AssistantContextService,
    is_simple_greeting,
)
from app.services.assistant_service import AssistantService


def _parse_sse_stream(raw_text: str) -> list[tuple[str, dict]]:
    """Parse raw SSE text into list of (event_name, json_payload)."""
    events: list[tuple[str, dict]] = []
    for block in raw_text.strip().split("\n\n"):
        if not block.strip():
            continue
        event_name = "message"
        data_lines: list[str] = []
        for line in block.splitlines():
            if line.startswith("event:"):
                event_name = line[6:].strip()
            elif line.startswith("data:"):
                data_lines.append(line[5:].strip())
        if data_lines:
            events.append((event_name, json.loads("\n".join(data_lines))))
    return events


class _FakeStreamAdapter(BaseProviderAdapter):
    """Test adapter supporting programmable token streams and failures."""

    def __init__(self, provider: ProviderType, behaviors: dict[str, list]):
        self._provider = provider
        self._behaviors = behaviors
        self.calls: list[str] = []

    @property
    def provider_type(self) -> ProviderType:
        return self._provider

    def get_supported_models(self) -> list[ModelDescriptor]:
        return [
            ModelDescriptor(
                model_id=mid,
                provider=self._provider,
                display_name=mid,
                capabilities={
                    ModelCapability.FAST_INFERENCE,
                    ModelCapability.STRUCTURED_OUTPUT,
                    ModelCapability.LONG_CONTEXT,
                },
                context_window=128000,
                cost_tier=CostTier.FREE,
                default_priority=10 + idx,
            )
            for idx, mid in enumerate(self._behaviors.keys())
        ]

    def classify_error(self, error: Exception, model: str):
        if isinstance(error, AIServiceUnavailableError):
            return error
        return AIServiceUnavailableError(str(error), model=model, status_code=503)

    async def generate_text(
        self,
        model: str,
        prompt: str,
        system_instruction: str | None = None,
        temperature: float = 0.7,
        timeout: float = 30.0,
        **kwargs,
    ) -> str:
        items = self._behaviors.get(model, [])
        parts = []
        for it in items:
            if isinstance(it, Exception):
                raise it
            parts.append(str(it))
        return "".join(parts)

    async def generate_text_stream(
        self,
        model: str,
        prompt: str,
        system_instruction: str | None = None,
        temperature: float = 0.7,
        timeout: float = 30.0,
        **kwargs,
    ) -> AsyncIterator[str]:
        self.calls.append(model)
        items = self._behaviors.get(model, [])
        for it in items:
            await asyncio.sleep(0)
            if isinstance(it, Exception):
                raise it
            yield str(it)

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
        raise NotImplementedError

    async def embed(
        self,
        text: str,
        model: str | None = None,
        max_retries: int = 1,
        base_delay_seconds: float = 0.5,
        **kwargs,
    ) -> list[float]:
        raise NotImplementedError


def test_greeting_uses_compact_prompt_and_narrow_matching():
    # Positive pure greetings
    assert is_simple_greeting("hi") is True
    assert is_simple_greeting("Hello!") is True
    assert is_simple_greeting("Hi, how are you?") is True
    assert is_simple_greeting("how can you help me?") is True
    assert is_simple_greeting("Thanks!") is True
    assert is_simple_greeting("Good morning") is True

    # Negative: career/action intent must STAY grounded
    assert is_simple_greeting("Hi, check my applications?") is False
    assert is_simple_greeting("Hey, what companies match me?") is False
    assert is_simple_greeting("Thanks, now draft a reply") is False
    assert is_simple_greeting("How should I draft an email to a recruiter?") is False
    assert is_simple_greeting("Hello, can you review my resume?") is False
    assert is_simple_greeting("Hi there, schedule a meeting tomorrow") is False

    fake_profile = SimpleNamespace(
        fullName="Ada Lovelace",
        personal=SimpleNamespace(fullName="Ada Lovelace", city="London", country="UK"),
        headline="Analytical Engine Architect",
        location="London",
        summary="Pioneer of computing.",
        skills=[SimpleNamespace(name="Difference Engine"), SimpleNamespace(name="Mathematics")],
        experience=[SimpleNamespace(title="Lead", company="Babbage Labs", startDate="1842", endDate="1843", bullets=["Wrote Note G"])],
        education=[SimpleNamespace(degree="BSc", institution="Cambridge", discipline="Math", endDate="1840")],
        certifications=[SimpleNamespace(name="Royal Society")],
    )

    svc = AssistantContextService()
    with patch("app.services.assistant_context_service.profile_repo") as mock_repo:
        mock_repo.get_by_user_id.return_value = fake_profile

        # Greeting on Dashboard (ROUTE chip only) uses compact prompt
        g_prompt, g_tags, g_mode = svc.build_prompt_for_message(
            "u1",
            "Hi, how are you?",
            [ContextChipData(id="r1", type="ROUTE", label="Dashboard", data={"route": "/"})],
        )
        assert g_mode == "greeting"
        assert "Ada" in g_prompt
        assert "Difference Engine" not in g_prompt
        assert "Babbage Labs" not in g_prompt
        assert "```tool_call" not in g_prompt
        assert "Mode: Greeting" in g_tags

        # Greeting with APPLICATION chip stays grounded
        _, _, app_mode = svc.build_prompt_for_message(
            "u1",
            "Hi",
            [ContextChipData(id="a1", type="APPLICATION", label="Stripe", data={"company": "Stripe"})],
        )
        assert app_mode == "grounded"

        # Career greeting stays grounded
        c_prompt, _, c_mode = svc.build_prompt_for_message("u1", "Hi, check my applications?", [])
        assert c_mode == "grounded"
        assert "Difference Engine" in c_prompt
        assert "```tool_call" in c_prompt


def test_advisory_prompt_notes_inactive_writes():
    svc = AssistantContextService()
    with patch("app.services.assistant_context_service.profile_repo") as mock_repo:
        mock_repo.get_by_user_id.return_value = None
        g_prompt, _ = svc.build_greeting_prompt("u1")
        s_prompt, _ = svc.build_system_prompt("u1", [])

    for prompt in (g_prompt, s_prompt):
        lower = prompt.lower()
        assert "gmail" in lower
        assert "calendar" in lower
        assert "drive" in lower
        assert "not active" in lower


@pytest.mark.asyncio
async def test_pre_first_token_failover_and_midstream_error():
    # Case 1: Pre-first-token 503 fails over cleanly to backup model
    registry = HealthRegistry()
    orch = AIOrchestrator(health_registry=registry, register_defaults=False)
    adapter = _FakeStreamAdapter(
        ProviderType.GEMINI,
        {
            "gemini-3.5-flash-lite": [AIServiceUnavailableError("503 overloaded", status_code=503)],
            "gemini-3.1-flash-lite": ["Hello ", "world!"],
        },
    )
    orch.register_adapter(adapter)

    req = ExecutionRequest(
        task=AITaskType.ASSISTANT_CHAT,
        user_id="user_1",
        prompt="Hi",
        metadata={"prompt_mode": "greeting"},
        skip_telemetry=True,
    )
    events = [
        evt
        async for evt in orch.execute_stream(
            req,
            explicit_model_chain=["gemini-3.5-flash-lite", "gemini-3.1-flash-lite"],
            custom_adapter=adapter,
        )
    ]
    phases = [e["phase"] for e in events if e["type"] == "status"]
    tokens = "".join(e["delta"] for e in events if e["type"] == "token")
    assert "routing" in phases
    assert "switching_backup" in phases
    assert tokens == "Hello world!"
    assert any(e["type"] == "complete" for e in events)
    assert registry.is_model_in_cooldown("user_1", "default_server_credential", "gemini-3.5-flash-lite")

    # Case 2: Mid-stream error after >= 1 token MUST NOT concatenate a second model
    registry2 = HealthRegistry()
    orch2 = AIOrchestrator(health_registry=registry2, register_defaults=False)
    adapter2 = _FakeStreamAdapter(
        ProviderType.GEMINI,
        {
            "gemini-3.5-flash-lite": ["Partial ", AIServiceUnavailableError("stream reset", status_code=503)],
            "gemini-3.1-flash-lite": ["SHOULD NOT APPEAR"],
        },
    )
    orch2.register_adapter(adapter2)
    req2 = ExecutionRequest(
        task=AITaskType.ASSISTANT_CHAT,
        user_id="user_1",
        prompt="Hi",
        metadata={"prompt_mode": "greeting"},
        skip_telemetry=True,
    )
    events2 = [
        evt
        async for evt in orch2.execute_stream(
            req2,
            explicit_model_chain=["gemini-3.5-flash-lite", "gemini-3.1-flash-lite"],
            custom_adapter=adapter2,
        )
    ]
    tokens2 = "".join(e["delta"] for e in events2 if e["type"] == "token")
    assert tokens2 == "Partial "
    assert "SHOULD NOT APPEAR" not in tokens2
    assert any(e["type"] == "midstream_error" for e in events2)
    assert adapter2.calls == ["gemini-3.5-flash-lite"]


@pytest.mark.asyncio
async def test_stream_single_telemetry_with_ttft_and_mode():
    recorded: list[dict] = []

    def _capture(user_id: str, record: dict):
        recorded.append(record)

    registry = HealthRegistry()
    orch = AIOrchestrator(health_registry=registry, register_defaults=False)
    adapter = _FakeStreamAdapter(
        ProviderType.GEMINI,
        {
            "gemini-3.5-flash-lite": [AIServiceUnavailableError("503", status_code=503)],
            "gemini-3.1-flash-lite": ["Hi ", "there!"],
        },
    )
    orch.register_adapter(adapter)

    cred = UserCredential(
        id="cred_p1",
        user_id="u_tel",
        provider=ProviderType.GEMINI,
        friendly_name="P1",
        encrypted_api_key="enc",
        masked_key="AIza...1",
        decrypted_key="dummy-key-1",
        project_scope=ProjectScope(scope_id="s1", scope_type=ScopeType.UNVERIFIED_UNIQUE, verified=False),
        cost_tier=CredentialTier.FREE_TIER,
    )
    profile = UserAIProfile(
        user_id="u_tel",
        cost_policy=CostPolicy.FREE_ONLY,
        allow_paid_fallback=False,
        credentials=[cred],
        task_routing={"assistant_chat": "cred_p1"},
    )
    settings_data = {
        "costPolicy": "FREE_ONLY",
        "allowPaidFallback": False,
        "allowAssistantCrossProviderFallback": False,
        "taskRouting": {"assistant_chat_pref_1": "cred_p1"},
    }
    creds_raw = [
        {
            "credentialId": "cred_p1",
            "provider": "gemini",
            "enabled": True,
            "encryptedApiKey": "enc",
            "costTier": "FREE_TIER",
        }
    ]

    engine = AssistantFallbackEngine()
    with (
        patch.object(engine, "_safe_load_user_ai_context", return_value=(settings_data, creds_raw)),
        patch.object(engine, "_build_user_credentials", return_value=[cred]),
        patch("app.db.repositories.ai_telemetry_repo.ai_telemetry_repo.record_execution", side_effect=_capture),
        patch.object(engine, "get_configured_dedicated_keys", return_value=[]),
        patch("app.services.ai_settings_service.ai_settings_service.load_user_ai_profile", return_value=profile),
    ):
        evts = [
            evt
            async for evt in engine.execute_turn_stream(
                prompt="Hi",
                system_instruction="sys",
                user_id="u_tel",
                override_orchestrator=orch,
                prompt_mode="greeting",
            )
        ]

    assert len(recorded) == 1
    rec = recorded[0]
    assert rec["success"] is True
    assert rec["promptMode"] == "greeting"
    assert isinstance(rec["ttftMs"], (int, float))
    assert isinstance(rec["totalMs"], (int, float))
    assert any(e["type"] == "complete" for e in evts)


@pytest.mark.asyncio
async def test_tool_call_buffering_no_raw_json():
    hop_outputs = [
        [
            "```tool_call\n",
            '{"tool_name": "search_applications", "arguments": {"query": "Stripe"}}\n',
            "```",
        ],
        ["You have ", "1 active application at Stripe."],
    ]
    call_idx = {"n": 0}

    class _MockFallback:
        async def execute_turn_stream(self, **kwargs):
            idx = call_idx["n"]
            call_idx["n"] += 1
            yield {"type": "status", "phase": "routing", "label": "Routing..."}
            for delta in hop_outputs[idx]:
                yield {"type": "token", "delta": delta}
            yield {
                "type": "complete",
                "result": SimpleNamespace(text="".join(hop_outputs[idx]), model_used="gemini-3.5-flash-lite"),
                "ttft_ms": 120.0,
                "total_ms": 250.0,
            }

    mock_conv = MagicMock()
    mock_conv.get_messages.return_value = []
    mock_ctx = MagicMock()
    mock_ctx.build_prompt_for_message.return_value = ("sys", ["Route: Dashboard"], "grounded")
    mock_ctx.enforce_context_budget.return_value = []

    svc = AssistantService(
        fallback_engine=_MockFallback(),  # type: ignore[arg-type]
        context_service=mock_ctx,
        conversation_repo=mock_conv,
    )
    persisted: list[dict] = []

    def _on_persist(fn, **kwargs):
        persisted.append(kwargs)

    with patch(
        "app.services.assistant_service.execute_career_read_tool",
        return_value={"applications": [{"company": "Stripe", "status": "interviewing"}]},
    ):
        raw_frames = [
            frame
            async for frame in svc.execute_chat_turn_stream(
                user_id="u_tool",
                request=AssistantChatRequest(conversation_id="conv_tool", message="Check my Stripe application"),
                on_persist=_on_persist,
            )
        ]

    events = _parse_sse_stream("".join(raw_frames))
    streamed_text = "".join(data["delta"] for name, data in events if name == "token")
    assert "```tool_call" not in streamed_text
    assert '"tool_name"' not in streamed_text
    assert "1 active application at Stripe." in streamed_text

    tool_events = [data for name, data in events if name == "tool_call"]
    assert [e["status"] for e in tool_events] == ["running", "completed"]

    done_events = [data for name, data in events if name == "done"]
    assert len(done_events) == 1
    assert done_events[0]["conversation_id"] == "conv_tool"
    assert done_events[0]["message_id"].startswith("msg_")
    assert len(persisted) == 1


@pytest.mark.asyncio
async def test_sse_stream_emits_tokens_and_cancels():
    class _FastFallback:
        async def execute_turn_stream(self, **kwargs):
            yield {"type": "status", "phase": "routing", "label": "Routing to flash-lite..."}
            for chunk in ["Hello ", "Ada", "!"]:
                yield {"type": "token", "delta": chunk}
            yield {
                "type": "complete",
                "result": SimpleNamespace(text="Hello Ada!", model_used="gemini-3.5-flash-lite"),
                "ttft_ms": 80.0,
                "total_ms": 140.0,
            }

    mock_conv = MagicMock()
    mock_conv.get_messages.return_value = []
    mock_ctx = MagicMock()
    mock_ctx.build_prompt_for_message.return_value = ("sys", ["Mode: Greeting"], "greeting")
    mock_ctx.enforce_context_budget.return_value = []

    svc = AssistantService(
        fallback_engine=_FastFallback(),  # type: ignore[arg-type]
        context_service=mock_ctx,
        conversation_repo=mock_conv,
    )

    # Normal stream emits tokens + done
    raw = [
        frame
        async for frame in svc.execute_chat_turn_stream(
            user_id="u_1",
            request=AssistantChatRequest(conversation_id="c_1", message="Hi"),
        )
    ]
    events = _parse_sse_stream("".join(raw))
    assert "".join(d["delta"] for n, d in events if n == "token") == "Hello Ada!"
    done = next(d for n, d in events if n == "done")
    assert done["conversation_id"] == "c_1"
    assert done["message_id"].startswith("msg_")
    assert done["mode"] == "greeting"

    # Disconnected client cancels cleanly without event: done
    calls = {"n": 0}

    async def _is_disc():
        calls["n"] += 1
        return calls["n"] >= 3

    disc_raw = [
        frame
        async for frame in svc.execute_chat_turn_stream(
            user_id="u_1",
            request=AssistantChatRequest(conversation_id="c_2", message="Hi"),
            is_disconnected=_is_disc,
        )
    ]
    disc_events = _parse_sse_stream("".join(disc_raw))
    assert not any(n == "done" for n, _ in disc_events)


def test_sse_auth_and_validation_before_200():
    from app.core.auth import get_authenticated_user_id

    client = TestClient(app)

    # Temporarily remove conftest autouse override to verify real 401 gate before SSE 200 header flush
    prev_override = app.dependency_overrides.pop(get_authenticated_user_id, None)
    try:
        resp_unauth = client.post(
            "/api/v1/assistant/chat/stream",
            json={"conversation_id": "c1", "message": "Hi"},
        )
        assert resp_unauth.status_code == 401
    finally:
        if prev_override is not None:
            app.dependency_overrides[get_authenticated_user_id] = prev_override

    # Invalid payload -> 422 before SSE 200 header flush
    app.dependency_overrides[get_authenticated_user_id] = lambda: "test_user"
    try:
        resp_bad = client.post(
            "/api/v1/assistant/chat/stream",
            json={"conversation_id": "c1", "message": ""},
        )
        assert resp_bad.status_code == 422

        # Valid request sets SSE headers properly
        async def _fake_stream(**kwargs):
            yield 'event: token\ndata: {"delta": "Ok"}\n\n'
            yield 'event: done\ndata: {"conversation_id": "c1", "message_id": "msg_1", "reply_text": "Ok"}\n\n'

        with patch("app.api.v1.assistant.assistant_service.execute_chat_turn_stream", side_effect=_fake_stream):
            resp_ok = client.post(
                "/api/v1/assistant/chat/stream",
                json={"conversation_id": "c1", "message": "Hi"},
            )
            assert resp_ok.status_code == 200
            assert "text/event-stream" in resp_ok.headers.get("content-type", "")
            assert resp_ok.headers.get("cache-control") == "no-cache"
            assert resp_ok.headers.get("x-accel-buffering") == "no"
    finally:
        if prev_override is not None:
            app.dependency_overrides[get_authenticated_user_id] = prev_override
        else:
            app.dependency_overrides.pop(get_authenticated_user_id, None)


def test_gemini_async_client_pool_loop_isolation():
    clear_gemini_client_pool()

    async def _get_one():
        return get_pooled_gemini_async_client("dummy-test-key", timeout_seconds=8.0)

    async def _get_twice():
        c1 = get_pooled_gemini_async_client("dummy-test-key", timeout_seconds=8.0)
        c2 = get_pooled_gemini_async_client("dummy-test-key", timeout_seconds=8.0)
        return c1, c2

    # Keep strong reference to c1_a so CPython cannot reuse its memory address
    c1_a, c1_b = asyncio.run(_get_twice())
    assert c1_a is c1_b  # Reused inside same event loop

    c2 = asyncio.run(_get_one())
    assert c2 is not c1_a  # Fresh client on new event loop (no Event loop is closed crash)
    clear_gemini_client_pool()


@pytest.mark.asyncio
async def test_openai_compat_adapters_stream_sse_and_done():
    sse_bytes = (
        b": keepalive\n\n"
        b'data: {"choices":[{"delta":{"content":"Hi "}}]}\n\n'
        b'data: {"choices":[{"delta":{"content":"from "}}]}\n\n'
        b'data: {"choices":[{"delta":{"content":"SSE!"}}]}\n\n'
        b"data: [DONE]\n\n"
    )

    class _StreamTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=sse_bytes)

    async with httpx.AsyncClient(transport=_StreamTransport()) as client:
        groq = GroqAdapter(api_key="dummy-groq", http_client=client)
        g_chunks = [c async for c in groq.generate_text_stream("openai/gpt-oss-20b", "Hi")]
        assert "".join(g_chunks) == "Hi from SSE!"

        openrouter = OpenRouterAdapter(api_key="dummy-or", http_client=client)
        o_chunks = [c async for c in openrouter.generate_text_stream("openrouter/free", "Hi")]
        assert "".join(o_chunks) == "Hi from SSE!"

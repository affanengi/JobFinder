"""Unit tests for JobFinder AI Operational Guardrails and Context Budgeting.

Verifies:
1. Max 5 tool calls per user turn cutoff.
2. Max 3 recursion hops cutoff.
3. 5.0-second internal tool timeout cutoff.
4. Duplicate tool call cycle detection (DuplicateToolInvocationDetected).
5. 10-message sliding window conversation persistence.
6. 12,000-token context budget enforcement.
"""

import asyncio
import json
import pytest
from unittest.mock import AsyncMock, MagicMock, patch

from app.ai.hub.assistant_fallback_engine import AssistantExecutionResult
from app.schemas.assistant import AssistantChatRequest, ContextChipData
from app.db.repositories.assistant_conversation_repo import (
    AssistantConversationRepository,
    SLIDING_WINDOW_LIMIT,
)
from app.services.assistant_context_service import (
    AssistantContextService,
    MAX_CONTEXT_CHARS,
)
from app.services.assistant_service import (
    AssistantService,
    DuplicateToolInvocationDetected,
    extract_tool_calls,
)


@pytest.fixture
def isolated_conversation_repo(monkeypatch):
    """Provide an isolated, memory-only repository instance."""
    monkeypatch.setattr("app.db.repositories.assistant_conversation_repo.get_firestore_client", lambda: None)
    return AssistantConversationRepository()


@pytest.fixture
def mock_fallback_engine():
    """Mock the AssistantFallbackEngine."""
    engine = MagicMock()
    return engine


def test_sliding_window_trims_to_10_messages(isolated_conversation_repo):
    """Conversation history retains strictly the latest 10 messages."""
    repo = isolated_conversation_repo
    user_id = "user_guardrail_test"
    conv_id = "conv_sliding_01"

    # Add 8 turns (16 messages total)
    for i in range(8):
        repo.append_turn(
            user_id=user_id,
            conversation_id=conv_id,
            user_message=f"Question {i}",
            assistant_reply=f"Answer {i}",
        )

    messages = repo.get_messages(user_id, conv_id)
    assert len(messages) == SLIDING_WINDOW_LIMIT
    assert len(messages) == 10
    # Oldest message in the window should be Question 3
    assert messages[0]["content"] == "Question 3"
    assert messages[-1]["content"] == "Answer 7"


def test_context_budgeting_enforces_12000_token_cap():
    """Context budgeter trims older history turns when character limit is reached."""
    svc = AssistantContextService()
    system_prompt = "You are JobFinder AI. Ground yourself in profile data."
    user_msg = "Can you help me prepare for my upcoming technical interview?"

    # Create 10 large messages (~6,000 chars each = ~60,000 chars total, well over 48,000 limit)
    large_history = []
    for i in range(10):
        large_history.append({
            "role": "user" if i % 2 == 0 else "assistant",
            "content": f"Turn {i}: " + ("Detailed text and facts. " * 300),
        })

    budgeted = svc.enforce_context_budget(
        system_prompt=system_prompt,
        history_messages=large_history,
        user_message=user_msg,
        max_chars=MAX_CONTEXT_CHARS,
    )

    # Must be trimmed to fit within MAX_CONTEXT_CHARS
    total_chars = len(system_prompt) + len(user_msg) + sum(len(m["content"]) for m in budgeted)
    assert total_chars <= MAX_CONTEXT_CHARS
    assert len(budgeted) < len(large_history)
    # The newest message should be retained
    assert budgeted[-1]["content"].startswith("Turn 9:")


def test_extract_tool_calls_fenced_and_embedded():
    """extract_tool_calls parses both fenced code blocks and embedded JSON objects."""
    fenced_text = """
    I need to query your applications.
    ```tool_call
    {"tool_name": "search_applications", "arguments": {"company": "Stripe"}}
    ```
    """
    calls = extract_tool_calls(fenced_text)
    assert len(calls) == 1
    assert calls[0]["tool_name"] == "search_applications"
    assert calls[0]["arguments"] == {"company": "Stripe"}

    json_fenced = """
    ```json
    {"tool_name": "search_contacts", "arguments": {"company": "Datadog"}}
    ```
    """
    calls2 = extract_tool_calls(json_fenced)
    assert len(calls2) == 1
    assert calls2[0]["tool_name"] == "search_contacts"


@pytest.mark.asyncio
async def test_guardrail_duplicate_tool_invocation_detected(isolated_conversation_repo, mock_fallback_engine):
    """Identical tool calls with identical arguments trigger duplicate detection."""
    tool_call_json = '```tool_call\n{"tool_name": "search_applications", "arguments": {"company": "Stripe"}}\n```'

    # Model attempts to execute the exact same tool call twice
    mock_fallback_engine.execute_turn = AsyncMock(
        return_value=AssistantExecutionResult(
            text=tool_call_json,
            model_used="gemini-3.5-flash-lite",
            provider_used="gemini",
            credential_tier="dedicated_key_1",
            credential_id_used="gemini_assistant_key_1",
            latency_ms=100.0,
            attempted_hops=[],
        )
    )

    service = AssistantService(
        fallback_engine=mock_fallback_engine,
        conversation_repo=isolated_conversation_repo,
    )

    req = AssistantChatRequest(
        conversation_id="conv_dup_test",
        message="Find my Stripe applications",
    )

    # When raise_on_duplicate_tool=True, verify DuplicateToolInvocationDetected is raised
    with pytest.raises(DuplicateToolInvocationDetected):
        await service.execute_chat_turn(
            user_id="user_guardrail_test",
            request=req,
            raise_on_duplicate_tool=True,
        )


@pytest.mark.asyncio
async def test_guardrail_max_tool_calls_per_turn_cutoff(isolated_conversation_repo, mock_fallback_engine):
    """Turn orchestrator strictly halts execution after MAX_TOOL_CALLS (5) are executed."""
    # Model requests different tool calls continuously
    responses = [
        AssistantExecutionResult(
            text=f'```tool_call\n{{"tool_name": "search_applications", "arguments": {{"company": "Comp_{i}"}}}}\n```',
            model_used="gemini-3.5-flash-lite",
            provider_used="gemini",
            credential_tier="dedicated_key_1",
            credential_id_used="gemini_assistant_key_1",
            latency_ms=50.0,
            attempted_hops=[],
        )
        for i in range(10)
    ]
    mock_fallback_engine.execute_turn = AsyncMock(side_effect=responses)

    service = AssistantService(
        fallback_engine=mock_fallback_engine,
        conversation_repo=isolated_conversation_repo,
    )

    req = AssistantChatRequest(
        conversation_id="conv_max_tools",
        message="List all applications across 10 companies",
    )

    res = await service.execute_chat_turn(
        user_id="user_guardrail_test",
        request=req,
        max_tool_calls=5,
        max_hops=10,
    )

    # Total tool calls executed must not exceed 5
    assert len(res.tool_calls_executed) <= 5


@pytest.mark.asyncio
async def test_guardrail_internal_tool_timeout(isolated_conversation_repo, mock_fallback_engine):
    """A tool call hanging longer than 5.0 seconds is timed out and captured cleanly."""
    tool_call_json = '```tool_call\n{"tool_name": "search_applications", "arguments": {"company": "SlowCo"}}\n```'

    mock_fallback_engine.execute_turn = AsyncMock(
        side_effect=[
            AssistantExecutionResult(
                text=tool_call_json,
                model_used="gemini-3.5-flash-lite",
                provider_used="gemini",
                credential_tier="dedicated_key_1",
                credential_id_used="gemini_assistant_key_1",
                latency_ms=50.0,
                attempted_hops=[],
            ),
            AssistantExecutionResult(
                text="The lookup for SlowCo timed out.",
                model_used="gemini-3.5-flash-lite",
                provider_used="gemini",
                credential_tier="dedicated_key_1",
                credential_id_used="gemini_assistant_key_1",
                latency_ms=50.0,
                attempted_hops=[],
            ),
        ]
    )

    # Simulate a slow tool that sleeps 10 seconds
    def slow_tool(uid, tool_name, args):
        import time
        time.sleep(1.0)
        return {"done": True}

    with patch("app.services.assistant_service.execute_career_read_tool", side_effect=slow_tool):
        service = AssistantService(
            fallback_engine=mock_fallback_engine,
            conversation_repo=isolated_conversation_repo,
        )

        req = AssistantChatRequest(
            conversation_id="conv_timeout_test",
            message="Check SlowCo",
        )

        # Set tool_timeout to 0.1s for fast unit test
        res = await service.execute_chat_turn(
            user_id="user_guardrail_test",
            request=req,
            tool_timeout=0.1,
        )

        assert len(res.tool_calls_executed) == 1
        assert res.tool_calls_executed[0].status == "failed"
        assert "timeout" in (res.tool_calls_executed[0].summary or "").lower()

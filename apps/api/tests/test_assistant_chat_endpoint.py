"""Integration tests for JobFinder AI Assistant Chat API Endpoint (/api/v1/assistant/chat)."""

import pytest
from fastapi.testclient import TestClient
from unittest.mock import AsyncMock, patch

from app.main import app
from app.ai.hub.assistant_fallback_engine import AssistantExecutionResult
from app.core.auth import get_authenticated_user_id
from app.db.repositories.profile_repo import profile_repo
from app.schemas.profile import (
    EducationFact,
    ExperienceFact,
    PersonalContact,
    Profile,
    SkillFact,
)

client = TestClient(app)

TEST_USER_ID = "user_assistant_api_test"


@pytest.fixture(autouse=True)
def setup_isolated_env(monkeypatch):
    """Ensure in-memory repository isolation."""
    monkeypatch.setattr("app.db.repositories.profile_repo.get_firestore_client", lambda: None)
    monkeypatch.setattr("app.db.repositories.application_repo.get_firestore_client", lambda: None)
    monkeypatch.setattr("app.db.repositories.opportunity_contact_repo.get_firestore_client", lambda: None)
    monkeypatch.setattr("app.db.repositories.assistant_conversation_repo.get_firestore_client", lambda: None)

    # Seed profile
    personal = PersonalContact(
        fullName="Maya Lin",
        email="maya@jobfinder.ai",
        city="Seattle",
        country="USA",
    )
    profile = Profile(
        userId=TEST_USER_ID,
        personal=personal,
        summary="Senior Infrastructure Engineer with extensive experience in Kubernetes and Go.",
        skills=[
            SkillFact(id="sk_1", name="Go", category="programming", proficiency="advanced", verified=True),
            SkillFact(id="sk_2", name="Kubernetes", category="tools", proficiency="advanced", verified=True),
        ],
        experience=[
            ExperienceFact(
                id="exp_1",
                company="HashiCorp",
                title="Staff Engineer",
                startDate="2022-01",
                current=True,
                bullets=["Maintained Terraform core provider plugins"],
                verified=True,
            )
        ],
        education=[
            EducationFact(
                id="edu_1",
                institution="University of Washington",
                degree="B.S.",
                field="Computer Science",
                endDate="2018",
                verified=True,
            )
        ],
    )
    profile_repo.save(profile)


def test_assistant_chat_unauthenticated_rejects_with_401():
    """Unauthenticated request without valid bearer credentials returns HTTP 401."""
    # Temporarily remove conftest's dependency override to test raw auth guard
    override = app.dependency_overrides.pop(get_authenticated_user_id, None)
    try:
        response = client.post(
            "/api/v1/assistant/chat",
            json={
                "conversation_id": "conv_unauth_01",
                "message": "Hello, who am I?",
            },
        )
        assert response.status_code == 401
    finally:
        if override:
            app.dependency_overrides[get_authenticated_user_id] = override


def test_assistant_chat_empty_message_validation_error():
    """Empty message violates min_length=1 constraint and returns HTTP 422."""
    response = client.post(
        "/api/v1/assistant/chat",
        headers={"Authorization": f"Bearer {TEST_USER_ID}"},
        json={
            "conversation_id": "conv_empty_01",
            "message": "",
        },
    )
    assert response.status_code == 422


def test_assistant_chat_authenticated_success():
    """Authenticated user sends message and receives grounded AssistantChatResponse."""
    mock_result = AssistantExecutionResult(
        text="Based on your profile, you are Maya Lin, a Senior Infrastructure Engineer with verified skills in Go and Kubernetes.",
        model_used="gemini-3.5-flash-lite",
        provider_used="gemini",
        credential_tier="dedicated_key_1",
        credential_id_used="gemini_assistant_key_1",
        latency_ms=120.0,
        attempted_hops=[],
    )

    with patch("app.ai.hub.assistant_fallback_engine.assistant_fallback_engine.execute_turn", new_callable=AsyncMock) as mock_exec:
        mock_exec.return_value = mock_result

        payload = {
            "conversation_id": "conv_success_01",
            "message": "What are my core verified skills?",
            "context_chips": [
                {
                    "id": "chip_route_01",
                    "type": "ROUTE",
                    "label": "/applications",
                    "data": {"route": "/applications"},
                },
                {
                    "id": "chip_app_01",
                    "type": "APPLICATION",
                    "label": "Stripe",
                    "data": {"company": "Stripe", "jobTitle": "Staff Engineer", "status": "interviewing"},
                },
            ],
        }

        response = client.post(
            "/api/v1/assistant/chat",
            headers={"Authorization": f"Bearer {TEST_USER_ID}"},
            json=payload,
        )

        assert response.status_code == 200
        data = response.json()

        assert data["conversation_id"] == "conv_success_01"
        assert "Maya Lin" in data["reply_text"]
        assert data["staged_action"] is None  # Phase 2 is strictly read-only
        assert isinstance(data["tool_calls_executed"], list)
        assert isinstance(data["context_used"], list)

        # Verify context chips and profile were grounded
        context_str = " ".join(data["context_used"])
        assert "Maya Lin" in context_str
        assert "Route: /applications" in context_str
        assert "Application: Stripe" in context_str


def test_assistant_conversations_lifecycle():
    """Test listing, retrieving details, and deleting conversations."""
    from app.db.repositories.assistant_conversation_repo import assistant_conversation_repo

    # Seed conversation
    cid = "conv_lifecycle_001"
    assistant_conversation_repo.save_conversation(
        user_id=TEST_USER_ID,
        conversation_id=cid,
        messages=[
            {"role": "user", "content": "What roles are available?", "timestamp": "2026-11-17T12:00:00Z"},
            {"role": "assistant", "content": "You have 3 active matches.", "timestamp": "2026-11-17T12:00:02Z"},
        ],
    )

    # 1. List conversations
    res_list = client.get(
        "/api/v1/assistant/conversations",
        headers={"Authorization": f"Bearer {TEST_USER_ID}"},
    )
    assert res_list.status_code == 200
    convs = res_list.json()["conversations"]
    assert len(convs) >= 1
    found = next((c for c in convs if c["conversation_id"] == cid), None)
    assert found is not None
    assert "What roles are available?" in found["title"]
    assert found["message_count"] == 2

    # 2. Get conversation detail
    res_detail = client.get(
        f"/api/v1/assistant/conversations/{cid}",
        headers={"Authorization": f"Bearer {TEST_USER_ID}"},
    )
    assert res_detail.status_code == 200
    detail = res_detail.json()
    assert detail["conversation_id"] == cid
    assert len(detail["messages"]) == 2
    assert detail["messages"][0]["role"] == "user"
    assert detail["messages"][0]["content"] == "What roles are available?"

    # 3. Delete conversation
    res_del = client.delete(
        f"/api/v1/assistant/conversations/{cid}",
        headers={"Authorization": f"Bearer {TEST_USER_ID}"},
    )
    assert res_del.status_code == 200
    assert res_del.json()["status"] == "deleted"

    # 4. Verify gone from list
    res_list_after = client.get(
        "/api/v1/assistant/conversations",
        headers={"Authorization": f"Bearer {TEST_USER_ID}"},
    )
    convs_after = res_list_after.json()["conversations"]
    assert not any(c["conversation_id"] == cid for c in convs_after)

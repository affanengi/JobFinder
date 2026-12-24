"""Integration tests for JobFinder AI Assistant Action Vault HTTP Endpoints."""

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.core.auth import get_authenticated_user_id
from app.core.config import settings

client = TestClient(app)

TEST_USER = "user_api_action_test"
TEST_SECRET = "super_secure_phase3_signing_secret_test_32chars!"


@pytest.fixture(autouse=True)
def setup_test_env(monkeypatch):
    """Isolate storage and configure ticket signing secret."""
    app.dependency_overrides.clear()
    monkeypatch.setattr("app.db.firebase.get_firestore_client", lambda: None)
    monkeypatch.setattr("app.services.action_vault_service.get_firestore_client", lambda: None)
    monkeypatch.setattr(settings, "TICKET_SIGNING_SECRET", TEST_SECRET)

    from app.services.action_vault_service import action_vault_service
    action_vault_service._memory_actions.clear()
    action_vault_service._memory_tickets.clear()
    yield
    app.dependency_overrides.clear()


def test_unauthenticated_requests_rejected():
    """All action endpoints require authentication (401)."""
    resp_stage = client.post(
        "/api/v1/assistant/actions/stage",
        json={"action_type": "T", "category": "GMAIL", "summary": "S", "parameters": {}},
    )
    assert resp_stage.status_code == 401

    resp_exec = client.post(
        "/api/v1/assistant/actions/act_123/execute",
        json={"approval_ticket": "fake_token"},
    )
    assert resp_exec.status_code == 401

    resp_get = client.get("/api/v1/assistant/actions/act_123")
    assert resp_get.status_code == 401


def test_stage_get_and_execute_action_flow():
    """Complete happy path for staging, querying, and executing an action via API."""
    app.dependency_overrides[get_authenticated_user_id] = lambda: TEST_USER

    # 1. Stage Action
    stage_payload = {
        "action_type": "CREATE_CALENDAR_EVENT",
        "category": "CALENDAR",
        "summary": "Schedule technical interview with Stripe",
        "parameters": {
            "title": "Stripe Tech Screen",
            "start_time": "2026-11-20T10:00:00Z",
            "end_time": "2026-11-20T11:00:00Z",
        },
        "truth_lock_grounded": True,
    }
    res_stage = client.post("/api/v1/assistant/actions/stage", json=stage_payload)
    assert res_stage.status_code == 201
    data_stage = res_stage.json()
    action_id = data_stage["action_id"]
    ticket_token = data_stage["approval_ticket"]
    assert action_id.startswith("act_")
    assert data_stage["status"] == "STAGED"
    assert ticket_token.startswith("tkt_")

    # 2. Query Action
    res_get = client.get(f"/api/v1/assistant/actions/{action_id}")
    assert res_get.status_code == 200
    data_get = res_get.json()
    assert data_get["action_id"] == action_id
    assert data_get["status"] == "STAGED"
    assert data_get["summary"] == "Schedule technical interview with Stripe"

    # 3. Execute Action with Valid Ticket
    exec_payload = {"approval_ticket": ticket_token}
    res_exec = client.post(f"/api/v1/assistant/actions/{action_id}/execute", json=exec_payload)
    assert res_exec.status_code == 200
    data_exec = res_exec.json()
    assert data_exec["action_id"] == action_id
    assert data_exec["status"] == "SUCCEEDED"
    assert data_exec["provider_event_id"] is not None

    # 4. Verify Terminal State in Action Vault
    res_get_terminal = client.get(f"/api/v1/assistant/actions/{action_id}")
    assert res_get_terminal.status_code == 200
    assert res_get_terminal.json()["status"] == "SUCCEEDED"

    # 5. Replay Attack: Using consumed ticket should fail (403 Forbidden)
    res_replay = client.post(f"/api/v1/assistant/actions/{action_id}/execute", json=exec_payload)
    assert res_replay.status_code in (403, 409)


def test_execute_with_tampered_ticket_fails():
    """Tampered token fails with 403 Forbidden."""
    app.dependency_overrides[get_authenticated_user_id] = lambda: TEST_USER

    stage_payload = {
        "action_type": "SEND_EMAIL",
        "category": "GMAIL",
        "summary": "Follow-up email",
        "parameters": {"to": "recruiter@example.com"},
    }
    res_stage = client.post("/api/v1/assistant/actions/stage", json=stage_payload)
    assert res_stage.status_code == 201
    action_id = res_stage.json()["action_id"]
    ticket_token = res_stage.json()["approval_ticket"]

    # Tamper token
    tampered_token = ticket_token[:-4] + "AAAA"
    res_exec = client.post(
        f"/api/v1/assistant/actions/{action_id}/execute",
        json={"approval_ticket": tampered_token},
    )
    assert res_exec.status_code == 403


def test_get_unknown_action_returns_404():
    """Querying non-existent action returns 404."""
    app.dependency_overrides[get_authenticated_user_id] = lambda: TEST_USER
    res = client.get("/api/v1/assistant/actions/act_nonexistent")
    assert res.status_code == 404

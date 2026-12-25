"""Targeted regression tests for the three audited backend bug fixes."""

from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.schemas.action_intent import ActionCategory, ActionIntentDocument, ActionStatus
from app.schemas.job import CanonicalJob, JobSourceRef
from app.services.action_vault_service import ActionVaultService
from app.services.job_analysis_service import JobAnalysisService


@pytest.mark.asyncio
async def test_list_expired_actions_uses_composite_collection_group_filters():
    """Verify query applies both status IN and lease_expires_at <= filters and stays enabled."""
    now = datetime.now(UTC)
    before_iso = now.isoformat()
    expired_iso = (now - timedelta(minutes=5)).isoformat()

    expired_doc_data = ActionIntentDocument(
        action_id="act_expired_01",
        user_id="user_test_cg",
        action_type="simulated_action",
        category=ActionCategory.INTERNAL,
        status=ActionStatus.PENDING_EXECUTION,
        parameters={"to": "test@example.com"},
        params_hash="hash_01",
        created_at=expired_iso,
        updated_at=expired_iso,
        expires_at=before_iso,
        worker_id="worker_1",
        lease_expires_at=expired_iso,
        fencing_token=1,
    ).model_dump()

    fake_doc = MagicMock()
    fake_doc.id = "act_expired_01"
    fake_doc.to_dict.return_value = expired_doc_data

    filters_seen: list[Any] = []
    limit_seen: list[int] = []

    class _FakeQuery:
        def where(self, *, filter: Any = None):
            assert filter is not None
            filters_seen.append(filter)
            return self

        def limit(self, value: int):
            limit_seen.append(value)
            return self

        def stream(self):
            return [fake_doc]

    mock_client = MagicMock()
    mock_client.collection_group.return_value = _FakeQuery()

    vault = ActionVaultService()
    with patch("app.services.action_vault_service.get_firestore_client", return_value=mock_client):
        results = await vault.list_expired_actions(before_iso=before_iso, limit=25)

    mock_client.collection_group.assert_called_once_with("ai_actions")
    assert len(filters_seen) == 2
    assert (filters_seen[0].field_path, filters_seen[0].op_string) == ("status", "in")
    assert filters_seen[0].value == [
        ActionStatus.PENDING_EXECUTION.value,
        ActionStatus.EXECUTING.value,
    ]
    assert (filters_seen[1].field_path, filters_seen[1].op_string) == ("lease_expires_at", "<=")
    assert filters_seen[1].value == before_iso
    assert limit_seen == [25]
    assert vault._firestore_collection_group_available is True
    assert [a.action_id for a in results] == ["act_expired_01"]


def test_job_analysis_service_default_provider_uses_gemini_api_key():
    """Default JobAnalysisService().ai_provider must not raise AttributeError for missing setting."""
    with patch("app.services.job_analysis_service.settings") as mock_settings:
        mock_settings.GEMINI_API_KEY = "dummy-test-key"
        service = JobAnalysisService()
        provider = service.ai_provider
        assert provider.api_key == "dummy-test-key"


@pytest.mark.asyncio
async def test_job_analysis_logs_exception_type_and_force_regenerate_replaces_fallback(caplog):
    """Fallback cache records can be refreshed cleanly via force_regenerate=True, and errors log type."""
    job = CanonicalJob(
        id="job_regen_01",
        title="Backend Engineer",
        company="Acme",
        location="Remote",
        workMode="remote",
        description="Build scalable Python FastAPI backend services and distributed task queues.",
        sourceRef=JobSourceRef(
            adapter="manual_url",
            originalUrl="https://example.com/jobs/1",
            sourceJobId="job_regen_01",
        ),
    )

    failing_provider = MagicMock()
    failing_provider.generate_structured = AsyncMock(side_effect=RuntimeError("boom"))

    fake_repo = MagicMock()
    stored: dict[str, object] = {}
    fake_repo.get_analysis_by_job_id.side_effect = lambda jid: stored.get(jid)
    fake_repo.save_analysis.side_effect = lambda res: stored.__setitem__(res.jobId, res) or res

    with patch("app.services.job_analysis_service.job_analysis_repo", fake_repo):
        service_fail = JobAnalysisService(ai_provider=failing_provider)
        with caplog.at_level("ERROR"):
            fb = await service_fail.analyze_job(job=job, force_regenerate=False)
        assert fb.source == "deterministic_fallback"
        assert "RuntimeError" in caplog.text

        # Simulate succeeding AI provider on force_regenerate=True replacing cached fallback
        ok_output = MagicMock()
        ok_output.roleCategory = "software_engineering"
        ok_output.roleFocus = "Python, FastAPI"
        ok_output.summary = "Backend engineering role."
        ok_output.requirements = []
        ok_output.requiredSkills = ["Python", "FastAPI"]
        ok_output.preferredSkills = []
        ok_output.responsibilities = []
        ok_output.qualifications = []
        ok_output.keywords = ["Python"]
        ok_output.softSkills = []
        ok_output.domainContext = ["Backend"]

        ok_provider = MagicMock()
        ok_provider.generate_structured = AsyncMock(return_value=ok_output)
        ok_provider.last_model_used = "gemini-3.5-flash-lite"

        service_ok = JobAnalysisService(ai_provider=ok_provider)
        refreshed = await service_ok.analyze_job(job=job, force_regenerate=True)
        assert refreshed.source == "ai_structured"
        assert stored[job.id].source == "ai_structured"  # type: ignore[attr-defined]

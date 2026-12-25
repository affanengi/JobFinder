"""Wave 3 Tests: Caching, Encrypted-Only Hygiene, Field Masks, Telemetry Indexes & Concurrency."""

import asyncio
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import httpx
import pytest

from app.core.auth import get_authenticated_user_id
from app.db.repositories.ai_credential_repo import AICredentialRepository
from app.db.repositories.ai_telemetry_repo import AITelemetryRepository
from app.db.repositories.company_intelligence_repo import CompanyIntelligenceRepository
from app.db.repositories.opportunity_contact_repo import OpportunityContactRepository
from app.main import app
from app.schemas.company_intelligence import CompanyIntelligenceResult
from app.schemas.opportunity_contact import DiscoveredContact
from app.schemas.profile import PersonalContact, Profile
from app.services.assistant_context_service import AssistantContextService
from app.services.profile_service import ProfileService


class _FakeDoc:
    def __init__(self, doc_id: str, data: dict):
        self.id = doc_id
        self._data = data
        self.exists = True

    def to_dict(self):
        return dict(self._data)


def test_credential_cache_invalidation_and_encrypted_only():
    repo = AICredentialRepository(in_memory=False, cache_ttl_seconds=60.0, max_cache_users=2)

    raw_db_calls = {"list": 0, "settings_get": 0}
    store_creds: dict[tuple[str, str], dict] = {
        ("u1", "c1"): {
            "credentialId": "c1",
            "provider": "gemini",
            "encryptedApiKey": "enc_u1_c1",
            "maskedApiKey": "AIza...1",
            "enabled": True,
            # Simulate legacy/accidental plaintext field that MUST NEVER enter cache
            "decryptedKey": "SECRET_SHOULD_NOT_CACHE",
            "apiKey": "RAW_SHOULD_NOT_CACHE",
        },
        ("u2", "c2"): {
            "credentialId": "c2",
            "provider": "groq",
            "encryptedApiKey": "enc_u2_c2",
            "maskedApiKey": "gsk_...2",
            "enabled": True,
        },
    }
    store_settings: dict[str, dict] = {
        "u1": {"costPolicy": "FREE_ONLY", "taskRouting": {"assistant_chat": "c1"}},
        "u2": {"costPolicy": "FREE_ONLY", "taskRouting": {"assistant_chat": "c2"}},
    }

    def _make_db():
        db = MagicMock()

        def _user_doc(uid: str):
            u_doc = MagicMock()

            def _subcoll(name: str):
                c = MagicMock()
                if name == "ai_credentials":
                    def _stream():
                        raw_db_calls["list"] += 1
                        return [_FakeDoc(cid, d) for (u, cid), d in store_creds.items() if u == uid]

                    c.stream.side_effect = _stream

                    def _cred_doc(cid: str):
                        cd = MagicMock()
                        cd.get.side_effect = lambda: SimpleNamespace(
                            exists=(uid, cid) in store_creds,
                            to_dict=lambda: dict(store_creds[(uid, cid)]),
                        )
                        cd.set.side_effect = lambda data: store_creds.__setitem__((uid, cid), dict(data))
                        cd.delete.side_effect = lambda: store_creds.pop((uid, cid), None)
                        return cd

                    c.document.side_effect = _cred_doc
                elif name == "ai_settings":
                    def _pref_doc(_doc_id: str):
                        pd = MagicMock()

                        def _get():
                            raw_db_calls["settings_get"] += 1
                            return SimpleNamespace(
                                exists=uid in store_settings,
                                to_dict=lambda: dict(store_settings[uid]),
                            )

                        pd.get.side_effect = _get
                        pd.set.side_effect = lambda data: store_settings.__setitem__(uid, dict(data))
                        return pd

                    c.document.side_effect = _pref_doc
                return c

            u_doc.collection.side_effect = _subcoll
            return u_doc

        db.collection.return_value.document.side_effect = _user_doc
        return db

    with patch.object(repo, "_get_db", side_effect=_make_db):
        # 1. First list hits Firestore; second hits cache
        creds_1 = repo.list_credentials("u1")
        creds_1_repeat = repo.list_credentials("u1")
        assert raw_db_calls["list"] == 1
        assert len(creds_1) == 1
        assert creds_1[0]["encryptedApiKey"] == "enc_u1_c1"
        assert "decryptedKey" not in creds_1[0]
        assert "apiKey" not in creds_1[0]
        # Verify returned copy cannot mutate cached entry
        creds_1[0]["maskedApiKey"] = "MUTATED"
        assert creds_1_repeat[0]["maskedApiKey"] == "AIza...1"
        assert repo.list_credentials("u1")[0]["maskedApiKey"] == "AIza...1"

        # 2. Strict tenant isolation
        creds_2 = repo.list_credentials("u2")
        assert len(creds_2) == 1
        assert creds_2[0]["credentialId"] == "c2"

        # 3. Verify cache internals contain zero plaintext key fields
        with repo._cache_lock:
            for cached_list, _ in repo._credentials_cache.values():
                for rec in cached_list:
                    for forbidden in ("apiKey", "decryptedKey", "decrypted_key", "rawKey", "key"):
                        assert forbidden not in rec

        # 4. Save invalidates u1 cache immediately
        repo.save_credential(
            "u1",
            "c1",
            {"credentialId": "c1", "provider": "gemini", "encryptedApiKey": "enc_new", "maskedApiKey": "AIza...N", "enabled": False},
        )
        assert repo.list_credentials("u1")[0]["encryptedApiKey"] == "enc_new"
        assert raw_db_calls["list"] == 3  # u1 initial + u2 initial + u1 post-save

        # 5. Delete invalidates u1 cache immediately
        assert repo.delete_credential("u1", "c1") is True
        assert repo.list_credentials("u1") == []
        assert raw_db_calls["list"] == 4

        # 6. Settings TTL cache + immediate invalidation on save
        s1 = repo.get_settings("u1")
        s1_again = repo.get_settings("u1")
        assert raw_db_calls["settings_get"] == 1
        assert s1 is not None and s1_again is not None
        s1["costPolicy"] = "MUTATED"
        assert repo.get_settings("u1")["costPolicy"] == "FREE_ONLY"  # type: ignore[index]

        repo.save_settings("u1", {"costPolicy": "FREE_PREFERRED", "taskRouting": {}})
        assert repo.get_settings("u1")["costPolicy"] == "FREE_PREFERRED"  # type: ignore[index]
        assert raw_db_calls["settings_get"] == 2

        # 7. Bounded LRU eviction (max_cache_users=2)
        repo.list_credentials("u3")
        with repo._cache_lock:
            assert len(repo._credentials_cache) <= 2


def test_contact_count_field_mask_and_invalidation():
    repo = OpportunityContactRepository(counts_ttl_seconds=30.0)
    captured_select: list[list[str]] = []
    stream_calls = {"n": 0}

    mock_docs = [
        _FakeDoc("c1", {"companyKey": "stripe", "companyName": "Stripe", "opportunityId": "opp_1"}),
        _FakeDoc("c2", {"companyKey": "stripe", "companyName": "Stripe", "opportunityId": "opp_2"}),
    ]

    mock_client = MagicMock()
    query_mock = (
        mock_client.collection.return_value.document.return_value.collection.return_value.where.return_value
    )

    def _select(fields: list[str]):
        captured_select.append(list(fields))
        sel = MagicMock()

        def _stream():
            stream_calls["n"] += 1
            return list(mock_docs)

        sel.stream.side_effect = _stream
        return sel

    query_mock.select.side_effect = _select

    with patch("app.db.repositories.opportunity_contact_repo.get_firestore_client", return_value=mock_client):
        counts_1 = repo.get_contact_counts_by_company_and_opp("u1")
        counts_2 = repo.get_contact_counts_by_company_and_opp("u1")

        assert stream_calls["n"] == 1  # Second call served from 30s TTL cache
        assert captured_select[0] == ["companyKey", "companyName", "opportunityId"]
        assert counts_1 == {"stripe": 2, "opp_1": 1, "opp_2": 1}
        assert counts_2 == {"stripe": 2, "opp_1": 1, "opp_2": 1}

        # Returned copy must not mutate cache
        counts_1["stripe"] = 999
        assert repo.get_contact_counts_by_company_and_opp("u1")["stripe"] == 2

        # Save invalidates cache
        contact = DiscoveredContact(
            id="c3",
            userId="u1",
            opportunityId="opp_3",
            companyName="Stripe",
            companyKey="stripe",
            fullName="Jane Recruiter",
            roleTitle="Technical Recruiter",
            roleCategory="recruiter",
        )
        repo.save_contact(contact)
        repo.get_contact_counts_by_company_and_opp("u1")
        assert stream_calls["n"] == 2

        # Delete invalidates cache
        repo.delete_contact("u1", "c3")
        repo.get_contact_counts_by_company_and_opp("u1")
        assert stream_calls["n"] == 3


def test_company_intelligence_cache_freshness():
    repo = CompanyIntelligenceRepository(freshness_ttl_seconds=30.0)
    stream_calls = {"n": 0}

    sample_intel = CompanyIntelligenceResult(
        id="ci_1",
        userId="u1",
        opportunityId="opp_1",
        companyName="Stripe",
        careersUrl="https://stripe.com/jobs",
        riskTier="NO_OBVIOUS_RED_FLAGS_FOUND",
        summary="Established payments company.",
        evaluatedDimensions={},
        ttlExpiresAt="2027-01-01T00:00:00+00:00",
    )

    mock_client = MagicMock()

    def _stream():
        stream_calls["n"] += 1
        return [_FakeDoc("opp_1", sample_intel.model_dump())]

    mock_client.collection.return_value.document.return_value.collection.return_value.stream.side_effect = _stream

    with patch("app.db.repositories.company_intelligence_repo.get_firestore_client", return_value=mock_client):
        res1 = repo.get_all_intelligence_for_user("u1")
        res2 = repo.get_all_intelligence_for_user("u1")
        assert stream_calls["n"] == 1  # Freshness flag skipped second Firestore stream
        assert "opp_1" in res1 and "stripe" in res2

        # Save invalidates freshness flag
        repo.save_intelligence(sample_intel)
        repo.get_all_intelligence_for_user("u1")
        assert stream_calls["n"] == 2

        # Delete invalidates freshness flag
        repo.delete_intelligence("u1", "opp_1")
        repo.get_all_intelligence_for_user("u1")
        assert stream_calls["n"] == 3


def test_telemetry_filtered_query_and_fallback():
    repo = AITelemetryRepository(in_memory=False, summary_cache_ttl_seconds=15.0)
    summary_streams = {"n": 0}
    filtered_calls = {"server_side": 0, "fallback": 0}

    sample_row = {
        "executionId": "exec_1",
        "userId": "u1",
        "task": "assistant_chat",
        "providerUsed": "gemini",
        "modelUsed": "gemini-3.5-flash-lite",
        "credentialIdUsed": "cred_1",
        "success": True,
        "latencyMs": 1200.0,
        "fallbackLevel": 0,
        "hopsCount": 1,
        "timestamp": "2026-12-24T10:00:00+00:00",
    }

    # Case 1: Server-side filtered query succeeds (indexes ready)
    db_ok = MagicMock()
    coll_ok = db_ok.collection.return_value.document.return_value.collection.return_value
    chain_ok = coll_ok.where.return_value
    chain_ok.where.return_value = chain_ok
    chain_ok.order_by.return_value.select.return_value.limit.return_value.stream.side_effect = (
        lambda: (filtered_calls.__setitem__("server_side", filtered_calls["server_side"] + 1) or [_FakeDoc("exec_1", sample_row)])
    )
    coll_ok.select.return_value.stream.side_effect = (
        lambda: (summary_streams.__setitem__("n", summary_streams["n"] + 1) or [_FakeDoc("exec_1", sample_row)])
    )

    with patch.object(repo, "_get_db", return_value=db_ok):
        page = repo.list_executions_paginated("u1", limit=10, task="assistant_chat", provider="gemini")
        assert filtered_calls["server_side"] == 1
        assert len(page["items"]) == 1

        # Summary 15s TTL cache hit & invalidation on record_execution
        sum_1 = repo.get_telemetry_summary_aggregate("u1")
        sum_2 = repo.get_telemetry_summary_aggregate("u1")
        assert summary_streams["n"] == 1
        assert sum_1["totalRequests"] == 1
        assert sum_2["totalRequests"] == 1

        repo.record_execution("u1", {**sample_row, "executionId": "exec_2"})
        repo.get_telemetry_summary_aggregate("u1")
        assert summary_streams["n"] == 2

    # Case 2: FailedPrecondition falls back cleanly to light-projected timestamp scan
    class FailedPrecondition(Exception):
        pass

    db_fb = MagicMock()
    coll_fb = db_fb.collection.return_value.document.return_value.collection.return_value
    chain_fb = coll_fb.where.return_value
    chain_fb.where.return_value = chain_fb
    chain_fb.order_by.return_value.select.return_value.limit.return_value.stream.side_effect = FailedPrecondition(
        "The query requires an index."
    )
    coll_fb.order_by.return_value.select.return_value.limit.return_value.stream.side_effect = (
        lambda: (filtered_calls.__setitem__("fallback", filtered_calls["fallback"] + 1) or [_FakeDoc("exec_1", sample_row)])
    )

    with patch.object(repo, "_get_db", return_value=db_fb):
        page_fb = repo.list_executions_paginated("u1", limit=10, task="assistant_chat", provider="gemini")
        assert filtered_calls["fallback"] == 1
        assert len(page_fb["items"]) == 1
        assert page_fb["items"][0]["executionId"] == "exec_1"


def test_profile_pure_read_cache_no_side_effects():
    with patch("app.services.profile_service.profile_repo") as mock_repo:
        mock_repo.get_by_user_id.return_value = None
        svc = ProfileService()
        # Reset save mock count from __init__ default profile seeding
        mock_repo.save.reset_mock()
        mock_repo.get_by_user_id.reset_mock()

        # Missing user returns None and NEVER calls repo.save()
        missing = svc.get_profile_readonly("brand_new_user_xyz")
        assert missing is None
        mock_repo.save.assert_not_called()

        # Existing user hits cache on second read and returns deep copy
        mock_repo.get_by_user_id.reset_mock()
        existing = Profile(
            userId="u_existing",
            personal=PersonalContact(fullName="Grace Hopper", email="grace@example.com"),
        )
        mock_repo.get_by_user_id.return_value = existing
        p1 = svc.get_profile_readonly("u_existing")
        p2 = svc.get_profile_readonly("u_existing")
        assert mock_repo.get_by_user_id.call_count == 1
        assert p1 is not None and p2 is not None
        p1.personal.fullName = "MUTATED"
        assert p2.personal.fullName == "Grace Hopper"
        assert svc.get_profile_readonly("u_existing").personal.fullName == "Grace Hopper"  # type: ignore[union-attr]

        # AssistantContextService routes through get_profile_readonly (no side effects)
        ctx = AssistantContextService()
        with patch("app.services.assistant_context_service.profile_service", svc):
            mock_repo.save.reset_mock()
            g_prompt, _ = ctx.build_greeting_prompt("brand_new_user_xyz")
            assert "JobFinder AI" in g_prompt
            mock_repo.save.assert_not_called()


@pytest.mark.asyncio
async def test_route_concurrency_non_blocking():
    def _slow_sync_list(_user_id: str):
        time.sleep(0.35)
        return []

    prev_override = app.dependency_overrides.get(get_authenticated_user_id)
    app.dependency_overrides[get_authenticated_user_id] = lambda: "u_conc"
    try:
        with patch(
            "app.api.v1.ai_settings.ai_settings_service.list_credentials",
            side_effect=_slow_sync_list,
        ):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                slow_task = asyncio.create_task(client.get("/api/v1/ai/credentials"))
                await asyncio.sleep(0.05)

                t0 = time.perf_counter()
                health_resp = await client.get("/api/v1/health")
                health_ms = (time.perf_counter() - t0) * 1000

                creds_resp = await slow_task

        assert creds_resp.status_code == 200
        assert health_resp.status_code == 200
        # Because /api/v1/ai/credentials is now `def` (thread pool), /api/v1/health does NOT block for 350ms
        assert health_ms < 200.0
    finally:
        if prev_override is not None:
            app.dependency_overrides[get_authenticated_user_id] = prev_override
        else:
            app.dependency_overrides.pop(get_authenticated_user_id, None)

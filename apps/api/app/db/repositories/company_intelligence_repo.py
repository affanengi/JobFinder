"""Cloud Firestore Repository for Company Intelligence and Scam Shield records."""

from collections import OrderedDict
import logging
import threading
import time
from typing import Optional

from app.db.firebase import get_firestore_client
from app.schemas.company_intelligence import CompanyIntelligenceResult

logger = logging.getLogger("jobFinder.db.company_intelligence_repo")


class CompanyIntelligenceRepository:
    """Handles tenant-isolated persistence and bounded TTL caching of company research records."""

    COLLECTION = "company_intelligence"
    FRESHNESS_TTL_SECONDS = 30.0
    MAX_FRESH_USERS = 500

    def __init__(self, freshness_ttl_seconds: float = FRESHNESS_TTL_SECONDS):
        # Key: "{userId}:{opportunityId}" -> CompanyIntelligenceResult
        self._memory_cache: dict[str, CompanyIntelligenceResult] = {}
        self._cache_lock = threading.Lock()
        self._freshness_ttl = freshness_ttl_seconds
        self._user_fresh_until: OrderedDict[str, float] = OrderedDict()

    def _cache_key(self, user_id: str, opportunity_id: str) -> str:
        return f"{user_id}:{opportunity_id}"

    def invalidate_user_freshness(self, user_id: str) -> None:
        """Invalidate the per-user 30s freshness marker so subsequent batch reads refresh."""
        with self._cache_lock:
            self._user_fresh_until.pop(user_id, None)

    def _collect_user_cache_locked(self, user_id: str) -> dict[str, CompanyIntelligenceResult]:
        prefix = f"{user_id}:"
        results: dict[str, CompanyIntelligenceResult] = {}
        for cache_key, intel in self._memory_cache.items():
            if cache_key.startswith(prefix):
                results[intel.opportunityId] = intel
                if intel.companyName:
                    results[intel.companyName.lower()] = intel
        return results

    def save_intelligence(self, intel: CompanyIntelligenceResult) -> CompanyIntelligenceResult:
        """Persist company intelligence record partitioned by user and opportunity."""
        key = self._cache_key(intel.userId, intel.opportunityId)
        with self._cache_lock:
            self._memory_cache[key] = intel
            self._user_fresh_until.pop(intel.userId, None)

        client = get_firestore_client()
        if client:
            try:
                # Strictly isolate tenant data under user's document path
                doc_ref = (
                    client.collection("users")
                    .document(intel.userId)
                    .collection(self.COLLECTION)
                    .document(intel.opportunityId)
                )
                doc_ref.set(intel.model_dump())
                logger.info(
                    f"Saved company intelligence {intel.id} for user={intel.userId} opp={intel.opportunityId}"
                )
            except Exception as e:
                logger.error(f"Error persisting company intelligence to Firestore: {e}")

        return intel

    def get_intelligence(
        self, user_id: str, opportunity_id: str
    ) -> Optional[CompanyIntelligenceResult]:
        """Fetch cached company intelligence record ensuring strict tenant isolation."""
        key = self._cache_key(user_id, opportunity_id)
        with self._cache_lock:
            cached = self._memory_cache.get(key)
        if cached is not None:
            return cached

        client = get_firestore_client()
        if client:
            try:
                doc = (
                    client.collection("users")
                    .document(user_id)
                    .collection(self.COLLECTION)
                    .document(opportunity_id)
                    .get()
                )
                if doc.exists:
                    data = doc.to_dict()
                    if data:
                        intel = CompanyIntelligenceResult.model_validate(data)
                        with self._cache_lock:
                            self._memory_cache[key] = intel
                        return intel
            except Exception as e:
                logger.error(
                    f"Error reading company intelligence for user={user_id} opp={opportunity_id} from Firestore: {e}"
                )

        return None

    def delete_intelligence(self, user_id: str, opportunity_id: str) -> bool:
        """Delete company intelligence record and invalidate user freshness."""
        key = self._cache_key(user_id, opportunity_id)
        with self._cache_lock:
            self._memory_cache.pop(key, None)
            self._user_fresh_until.pop(user_id, None)

        client = get_firestore_client()
        if client:
            try:
                client.collection("users").document(user_id).collection(self.COLLECTION).document(
                    opportunity_id
                ).delete()
                return True
            except Exception as e:
                logger.error(f"Error deleting company intelligence: {e}")
                return False
        return True

    def get_all_intelligence_for_user(self, user_id: str) -> dict[str, CompanyIntelligenceResult]:
        """Fetch all company intelligence records for a user with a bounded 30s freshness window."""
        now = time.monotonic()
        with self._cache_lock:
            fresh_until = self._user_fresh_until.get(user_id)
            if fresh_until is not None and now < fresh_until:
                self._user_fresh_until.move_to_end(user_id)
                return self._collect_user_cache_locked(user_id)
            if fresh_until is not None:
                self._user_fresh_until.pop(user_id, None)
            results = self._collect_user_cache_locked(user_id)

        client = get_firestore_client()
        if client:
            fetched: list[CompanyIntelligenceResult] = []
            try:
                docs = (
                    client.collection("users")
                    .document(user_id)
                    .collection(self.COLLECTION)
                    .stream()
                )
                for doc in docs:
                    data = doc.to_dict()
                    if data:
                        fetched.append(CompanyIntelligenceResult.model_validate(data))
            except Exception as e:
                logger.error(f"Error streaming all intelligence for user={user_id}: {e}")
                return results

            with self._cache_lock:
                for intel in fetched:
                    self._memory_cache[self._cache_key(user_id, intel.opportunityId)] = intel
                    results[intel.opportunityId] = intel
                    if intel.companyName:
                        results[intel.companyName.lower()] = intel
                self._user_fresh_until[user_id] = time.monotonic() + self._freshness_ttl
                self._user_fresh_until.move_to_end(user_id)
                while len(self._user_fresh_until) > self.MAX_FRESH_USERS:
                    self._user_fresh_until.popitem(last=False)

        return results

    def get_intelligence_for_company(
        self, user_id: str, company_name: str, opportunity_ids: set[str]
    ) -> Optional[CompanyIntelligenceResult]:
        """Retrieve company intelligence matching any opportunity ID or the company name in a single efficient check."""
        with self._cache_lock:
            for opp_id in opportunity_ids:
                key = self._cache_key(user_id, opp_id)
                if key in self._memory_cache:
                    return self._memory_cache[key]

        user_intel_map = self.get_all_intelligence_for_user(user_id)
        for opp_id in opportunity_ids:
            if opp_id in user_intel_map:
                return user_intel_map[opp_id]

        if company_name and company_name.lower() in user_intel_map:
            return user_intel_map[company_name.lower()]

        return None


company_intelligence_repo = CompanyIntelligenceRepository()

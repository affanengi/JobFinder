"""Cloud Firestore Repository for User AI Execution Telemetry."""

from collections import OrderedDict
import copy
import logging
import threading
import time
from typing import Any

from google.cloud.firestore_v1.base_query import FieldFilter

from app.core.config import settings
from app.db.firebase import get_firestore_client

logger = logging.getLogger("jobFinder.db.ai_telemetry_repo")

# Lightweight list projection fields (excludes large attemptedHops/raw stack payloads)
_LIST_PROJECTION_FIELDS = [
    "executionId",
    "userId",
    "operationId",
    "task",
    "providerUsed",
    "modelUsed",
    "credentialIdUsed",
    "success",
    "latencyMs",
    "totalMs",
    "ttftMs",
    "promptMode",
    "fallbackLevel",
    "hopsCount",
    "failureCategory",
    "costTier",
    "preferenceConfigured",
    "preferredCredentialId",
    "preferredRouteSkipped",
    "preferredRouteSkipReason",
    "timestamp",
]


class AITelemetryRepository:
    """Manages persistence and retrieval of execution telemetry records in Cloud Firestore.

    Strict User Scoping: `users/{userId}/ai_telemetry/{executionId}`
    """

    SUMMARY_CACHE_TTL_SECONDS = 15.0
    MAX_SUMMARY_CACHE_ENTRIES = 500
    # Balanced fallback scan cap while composite indexes finish building in Firestore
    FALLBACK_MAX_SCAN = 250

    def __init__(
        self,
        in_memory: bool = False,
        summary_cache_ttl_seconds: float = SUMMARY_CACHE_TTL_SECONDS,
    ):
        self._in_memory = in_memory
        # Key: (userId, executionId) -> dict[str, Any]
        self._memory_telemetry: dict[tuple[str, str], dict[str, Any]] = {}
        # Bounded 15s TTL summary cache: (user_id, norm_task, norm_provider) -> (summary, expires_at)
        self._summary_ttl = summary_cache_ttl_seconds
        self._summary_lock = threading.Lock()
        self._summary_cache: OrderedDict[tuple[str, str, str], tuple[dict[str, Any], float]] = OrderedDict()

    def invalidate_summary_cache(self, user_id: str) -> None:
        """Invalidate all cached telemetry summaries for a user immediately on new write."""
        with self._summary_lock:
            for k in [key for key in self._summary_cache if key[0] == user_id]:
                self._summary_cache.pop(k, None)

    def _get_db(self):
        if self._in_memory:
            return None
        try:
            return get_firestore_client()
        except Exception as e:
            if settings.ENVIRONMENT == "production":
                logger.critical(
                    f"Cloud Firestore is required in production but failed to initialize: {e}"
                )
                raise RuntimeError(f"Cloud Firestore connection failed in production: {e}") from e
            logger.warning(
                f"Cloud Firestore unavailable in {settings.ENVIRONMENT} ({e}). Falling back to isolated in-memory telemetry store."
            )
            return None

    def record_execution(self, user_id: str, record: dict[str, Any]) -> dict[str, Any]:
        """Save a new execution telemetry record scoped strictly to the authenticated user."""
        execution_id = record.get("executionId")
        if not execution_id:
            raise ValueError("Execution record must include an 'executionId'.")

        # Guarantee no secrets or prompts are stored
        sanitized = {
            k: v
            for k, v in record.items()
            if k
            not in (
                "prompt",
                "system_instruction",
                "text",
                "structured_data",
                "apiKey",
                "api_key",
                "decrypted_key",
                "decryptedKey",
                "rawKey",
            )
        }

        # In-memory storage cache & immediate summary cache invalidation
        self._memory_telemetry[(user_id, execution_id)] = sanitized
        self.invalidate_summary_cache(user_id)

        db = self._get_db()
        if db is not None:
            try:
                doc_ref = (
                    db.collection("users")
                    .document(user_id)
                    .collection("ai_telemetry")
                    .document(execution_id)
                )
                doc_ref.set(sanitized)
                logger.debug(
                    f"Recorded telemetry event {execution_id} for user {user_id} ({sanitized.get('providerUsed')}:{sanitized.get('modelUsed')})"
                )
                return sanitized
            except Exception as e:
                logger.warning(f"Firestore error persisting telemetry for user {user_id}: {e}")
                return sanitized

        return sanitized

    def list_executions(self, user_id: str, limit: int = 50) -> list[dict[str, Any]]:
        """Fetch recent execution telemetry records for the authenticated user."""
        db = self._get_db()
        if db is not None:
            try:
                coll_ref = (
                    db.collection("users")
                    .document(user_id)
                    .collection("ai_telemetry")
                    .order_by("timestamp", direction="DESCENDING")
                    .limit(limit)
                )
                docs = coll_ref.stream()
                results = []
                for doc in docs:
                    data = doc.to_dict()
                    if data:
                        results.append(data)
                return results
            except Exception as e:
                logger.warning(f"Firestore error querying telemetry for user {user_id}: {e}; falling back to memory store.")

        # In-memory fallback
        user_records = [v for (uid, _eid), v in self._memory_telemetry.items() if uid == user_id]
        user_records.sort(key=lambda r: r.get("timestamp", ""), reverse=True)
        return user_records[:limit]

    def list_executions_paginated(
        self,
        user_id: str,
        limit: int = 20,
        cursor: str | None = None,
        task: str | None = None,
        provider: str | None = None,
    ) -> dict[str, Any]:
        """Fetch paginated execution telemetry records using cursor-based pagination."""
        from app.ai.hub.task_key_normalizer import get_task_aliases

        task_aliases = get_task_aliases(task) if task else []

        db = self._get_db()
        if db is not None:
            try:
                coll_ref = (
                    db.collection("users")
                    .document(user_id)
                    .collection("ai_telemetry")
                )

                # If no filters are provided, single-field index on timestamp is used directly
                if not task_aliases and not provider:
                    query = (
                        coll_ref.order_by("timestamp", direction="DESCENDING")
                        .select(_LIST_PROJECTION_FIELDS)
                    )
                    if cursor:
                        query = query.start_after([cursor])

                    docs = list(query.limit(limit + 1).stream())
                    has_more = len(docs) > limit
                    items_docs = docs[:limit]
                    items = [d.to_dict() for d in items_docs if d.to_dict()]
                    next_cursor = items[-1].get("timestamp") if (has_more and items) else None

                    return {
                        "items": items,
                        "next_cursor": next_cursor,
                        "has_more": has_more,
                    }
                else:
                    # Prefer server-side filtered + ordered composite index query (WS-D.3).
                    # If composite indexes are missing or still building, fall back safely to
                    # light-projected timestamp-DESC scanning (FALLBACK_MAX_SCAN=250).
                    try:
                        filtered_q = coll_ref
                        if task_aliases:
                            if len(task_aliases) == 1:
                                filtered_q = filtered_q.where(
                                    filter=FieldFilter("task", "==", task_aliases[0])
                                )
                            else:
                                filtered_q = filtered_q.where(
                                    filter=FieldFilter("task", "in", task_aliases[:10])
                                )
                        if provider:
                            filtered_q = filtered_q.where(
                                filter=FieldFilter("providerUsed", "==", provider.lower())
                            )
                        filtered_q = (
                            filtered_q.order_by("timestamp", direction="DESCENDING")
                            .select(_LIST_PROJECTION_FIELDS)
                        )
                        if cursor:
                            filtered_q = filtered_q.start_after([cursor])

                        docs = list(filtered_q.limit(limit + 1).stream())
                        has_more = len(docs) > limit
                        items_docs = docs[:limit]
                        items = [d.to_dict() for d in items_docs if d.to_dict()]
                        next_cursor = items[-1].get("timestamp") if (has_more and items) else None
                        return {
                            "items": items,
                            "next_cursor": next_cursor,
                            "has_more": has_more,
                        }
                    except Exception as idx_err:
                        err_str = str(idx_err)
                        if not (
                            "FailedPrecondition" in type(idx_err).__name__
                            or "index" in err_str.lower()
                            or "400" in err_str
                        ):
                            raise
                        logger.info(
                            f"[AI_TELEMETRY] Composite index unavailable for filtered query ({idx_err.__class__.__name__}); "
                            f"using light-projected fallback scan (max_scan={self.FALLBACK_MAX_SCAN})."
                        )

                    query = (
                        coll_ref.order_by("timestamp", direction="DESCENDING")
                        .select(_LIST_PROJECTION_FIELDS)
                    )
                    if cursor:
                        query = query.start_after([cursor])

                    matched_items: list[dict[str, Any]] = []
                    has_more = False

                    for doc in query.limit(self.FALLBACK_MAX_SCAN).stream():
                        data = doc.to_dict()
                        if not data:
                            continue
                        if task_aliases and data.get("task") not in task_aliases:
                            continue
                        if provider and str(data.get("providerUsed", "")).lower() != provider.lower():
                            continue

                        if len(matched_items) < limit:
                            matched_items.append(data)
                        else:
                            has_more = True
                            break

                    next_cursor = matched_items[-1].get("timestamp") if (has_more and matched_items) else None

                    return {
                        "items": matched_items,
                        "next_cursor": next_cursor,
                        "has_more": has_more,
                    }
            except Exception as e:
                logger.warning(
                    f"Firestore error querying paginated telemetry for user {user_id} ({e}); falling back to memory store."
                )

        # In-memory fallback
        user_records = [v for (uid, _eid), v in self._memory_telemetry.items() if uid == user_id]
        if task_aliases:
            user_records = [r for r in user_records if r.get("task") in task_aliases]
        if provider:
            user_records = [
                r for r in user_records if str(r.get("providerUsed", "")).lower() == provider.lower()
            ]

        user_records.sort(key=lambda r: r.get("timestamp", ""), reverse=True)

        if cursor:
            start_idx = 0
            for i, r in enumerate(user_records):
                if r.get("timestamp") == cursor:
                    start_idx = i + 1
                    break
                elif r.get("timestamp", "") < cursor:
                    start_idx = i
                    break
            user_records = user_records[start_idx:]

        has_more = len(user_records) > limit
        items = user_records[:limit]
        next_cursor = items[-1].get("timestamp") if (has_more and items) else None

        return {
            "items": items,
            "next_cursor": next_cursor,
            "has_more": has_more,
        }

    def get_telemetry_summary_aggregate(
        self,
        user_id: str,
        task: str | None = None,
        provider: str | None = None,
    ) -> dict[str, Any]:
        """Compute aggregated statistics across full user history using bounded-memory streaming projection."""
        from app.ai.hub.task_key_normalizer import get_task_aliases, normalize_task_key
        from app.ai.hub.telemetry_classifier import classify_execution_result

        task_aliases = get_task_aliases(task) if task else []
        norm_provider = provider.lower() if provider else None
        cache_key = (user_id, (task or "").strip().lower(), norm_provider or "")

        now = time.monotonic()
        with self._summary_lock:
            cached = self._summary_cache.get(cache_key)
            if cached is not None:
                summary_val, expires_at = cached
                if now < expires_at:
                    self._summary_cache.move_to_end(cache_key)
                    return copy.deepcopy(summary_val)
                self._summary_cache.pop(cache_key, None)

        total_requests = 0
        successful_requests = 0
        failed_requests = 0
        indeterminate_requests = 0
        latency_sum = 0.0
        valid_latency_count = 0
        fallback_count = 0
        provider_distribution: dict[str, int] = {}
        task_distribution: dict[str, int] = {}

        db = self._get_db()
        if db is not None:
            try:
                coll_ref = (
                    db.collection("users")
                    .document(user_id)
                    .collection("ai_telemetry")
                )
                query = coll_ref
                if task_aliases:
                    if len(task_aliases) == 1:
                        query = query.where(filter=FieldFilter("task", "==", task_aliases[0]))
                    else:
                        query = query.where(filter=FieldFilter("task", "in", task_aliases[:10]))
                if norm_provider:
                    query = query.where(filter=FieldFilter("providerUsed", "==", norm_provider))

                # Server-side field projection strips heavy prompt/raw output data
                query = query.select(
                    ["success", "latencyMs", "fallbackLevel", "hopsCount", "providerUsed", "task", "attemptedHops"]
                )

                docs_stream = query.stream()
                for doc in docs_stream:
                    data = doc.to_dict()
                    if not data:
                        continue

                    total_requests += 1

                    # 1. Result classification
                    result = classify_execution_result(data.get("success"), data.get("attemptedHops"))
                    if result == "SUCCESS":
                        successful_requests += 1
                    elif result == "FAILURE":
                        failed_requests += 1
                    else:
                        indeterminate_requests += 1

                    # 2. Latency handling (strictly exclude missing/nonpositive)
                    lat = data.get("latencyMs")
                    if lat is not None and isinstance(lat, (int, float)) and not isinstance(lat, bool) and lat > 0:
                        latency_sum += float(lat)
                        valid_latency_count += 1

                    # 3. Fallback count
                    f_level = data.get("fallbackLevel")
                    h_count = data.get("hopsCount")
                    is_f_fallback = isinstance(f_level, int) and not isinstance(f_level, bool) and f_level > 0
                    is_h_fallback = isinstance(h_count, int) and not isinstance(h_count, bool) and h_count > 1
                    if is_f_fallback or is_h_fallback:
                        fallback_count += 1

                    # 4. Distributions
                    p_key = str(data.get("providerUsed", "unknown")).lower()
                    provider_distribution[p_key] = provider_distribution.get(p_key, 0) + 1

                    t_key = normalize_task_key(str(data.get("task", "unknown")))
                    task_distribution[t_key] = task_distribution.get(t_key, 0) + 1

            except Exception as e:
                logger.warning(f"Firestore error calculating streaming summary for user {user_id}: {e}; falling back to memory store.")
                # Fall back to in-memory summary calculation below
                db = None

        if db is None:
            # In-memory storage iteration
            user_records = [v for (uid, _eid), v in self._memory_telemetry.items() if uid == user_id]
            for data in user_records:
                # Apply task and provider filters in memory
                if task_aliases and data.get("task") not in task_aliases:
                    continue
                if norm_provider and str(data.get("providerUsed", "")).lower() != norm_provider:
                    continue

                total_requests += 1

                result = classify_execution_result(data.get("success"), data.get("attemptedHops"))
                if result == "SUCCESS":
                    successful_requests += 1
                elif result == "FAILURE":
                    failed_requests += 1
                else:
                    indeterminate_requests += 1

                lat = data.get("latencyMs")
                if lat is not None and isinstance(lat, (int, float)) and not isinstance(lat, bool) and lat > 0:
                    latency_sum += float(lat)
                    valid_latency_count += 1

                f_level = data.get("fallbackLevel")
                h_count = data.get("hopsCount")
                is_f_fallback = isinstance(f_level, int) and not isinstance(f_level, bool) and f_level > 0
                is_h_fallback = isinstance(h_count, int) and not isinstance(h_count, bool) and h_count > 1
                if is_f_fallback or is_h_fallback:
                    fallback_count += 1

                p_key = str(data.get("providerUsed", "unknown")).lower()
                provider_distribution[p_key] = provider_distribution.get(p_key, 0) + 1

                t_key = normalize_task_key(str(data.get("task", "unknown")))
                task_distribution[t_key] = task_distribution.get(t_key, 0) + 1

        # Denominator isolation: successRate is computed strictly over known outcomes
        known_outcomes = successful_requests + failed_requests
        success_rate = (
            round((successful_requests / known_outcomes) * 100.0, 1)
            if known_outcomes > 0
            else 0.0
        )
        avg_latency = (
            round(latency_sum / valid_latency_count, 1)
            if valid_latency_count > 0
            else 0.0
        )

        summary = {
            "totalRequests": total_requests,
            "successfulRequests": successful_requests,
            "failedRequests": failed_requests,
            "indeterminateRequests": indeterminate_requests,
            "successRate": success_rate,
            "averageLatencyMs": avg_latency,
            "fallbackCount": fallback_count,
            "providerDistribution": provider_distribution,
            "taskDistribution": task_distribution,
        }
        with self._summary_lock:
            self._summary_cache[cache_key] = (copy.deepcopy(summary), time.monotonic() + self._summary_ttl)
            self._summary_cache.move_to_end(cache_key)
            while len(self._summary_cache) > self.MAX_SUMMARY_CACHE_ENTRIES:
                self._summary_cache.popitem(last=False)
        return summary

    def clear_memory(self) -> None:
        """Clear in-memory telemetry storage and summary cache (for testing)."""
        self._memory_telemetry.clear()
        with self._summary_lock:
            self._summary_cache.clear()


ai_telemetry_repo = AITelemetryRepository()

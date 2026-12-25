"""Cloud Firestore Repository for Encrypted AI Credentials and User Settings."""

from collections import OrderedDict
import copy
import logging
import threading
import time
from typing import Any

from app.core.config import settings
from app.db.firebase import get_firestore_client

logger = logging.getLogger("jobFinder.db.ai_credential_repo")

_PLAINTEXT_KEY_FIELDS = frozenset(("apiKey", "decryptedKey", "decrypted_key", "rawKey", "key"))


def _strip_plaintext_fields(data: dict[str, Any]) -> dict[str, Any]:
    """Ensure cached/persisted credential records never contain raw plaintext API keys."""
    return {k: v for k, v in data.items() if k not in _PLAINTEXT_KEY_FIELDS}


class AICredentialRepository:
    """Manages persistence of encrypted credentials and AI preferences in Cloud Firestore.

    Strict Data Partitioning:
    - Credentials: `users/{userId}/ai_credentials/{credentialId}`
    - Preferences: `users/{userId}/ai_settings/preferences`

    Caching Security & Locking:
    - Caches encrypted Firestore records ONLY (never decrypted plaintext keys).
    - `threading.Lock()` is held strictly around in-memory dict reads/writes/evictions.
    - Returns deep copies so callers cannot mutate shared cached entries.
    """

    DEFAULT_CACHE_TTL_SECONDS = 60.0
    MAX_CACHE_USERS = 500

    def __init__(
        self,
        in_memory: bool = False,
        cache_ttl_seconds: float = DEFAULT_CACHE_TTL_SECONDS,
        max_cache_users: int = MAX_CACHE_USERS,
    ):
        self._in_memory = in_memory
        self._cache_ttl = cache_ttl_seconds
        self._max_cache_users = max_cache_users
        self._cache_lock = threading.Lock()
        # Bounded per-user TTL caches (encrypted records only)
        self._credentials_cache: OrderedDict[str, tuple[list[dict[str, Any]], float]] = OrderedDict()
        self._settings_cache: OrderedDict[str, tuple[dict[str, Any] | None, float]] = OrderedDict()
        # In-memory storage for test/mock environments only
        self._memory_credentials: dict[tuple[str, str], dict[str, Any]] = {}
        self._memory_settings: dict[str, dict[str, Any]] = {}

    def _get_cached_credentials(self, user_id: str) -> list[dict[str, Any]] | None:
        now = time.monotonic()
        with self._cache_lock:
            entry = self._credentials_cache.get(user_id)
            if entry is None:
                return None
            records, expires_at = entry
            if now >= expires_at:
                self._credentials_cache.pop(user_id, None)
                return None
            self._credentials_cache.move_to_end(user_id)
            return copy.deepcopy(records)

    def _set_cached_credentials(self, user_id: str, records: list[dict[str, Any]]) -> None:
        sanitized_list = [copy.deepcopy(_strip_plaintext_fields(r)) for r in records]
        expires_at = time.monotonic() + self._cache_ttl
        with self._cache_lock:
            self._credentials_cache[user_id] = (sanitized_list, expires_at)
            self._credentials_cache.move_to_end(user_id)
            while len(self._credentials_cache) > self._max_cache_users:
                self._credentials_cache.popitem(last=False)

    def _get_cached_settings(self, user_id: str) -> tuple[bool, dict[str, Any] | None]:
        now = time.monotonic()
        with self._cache_lock:
            entry = self._settings_cache.get(user_id)
            if entry is None:
                return False, None
            data, expires_at = entry
            if now >= expires_at:
                self._settings_cache.pop(user_id, None)
                return False, None
            self._settings_cache.move_to_end(user_id)
            return True, copy.deepcopy(data)

    def _set_cached_settings(self, user_id: str, data: dict[str, Any] | None) -> None:
        cloned = copy.deepcopy(data)
        expires_at = time.monotonic() + self._cache_ttl
        with self._cache_lock:
            self._settings_cache[user_id] = (cloned, expires_at)
            self._settings_cache.move_to_end(user_id)
            while len(self._settings_cache) > self._max_cache_users:
                self._settings_cache.popitem(last=False)

    def invalidate_credentials(self, user_id: str) -> None:
        """Immediately evict cached credentials for a user."""
        with self._cache_lock:
            self._credentials_cache.pop(user_id, None)

    def invalidate_settings(self, user_id: str) -> None:
        """Immediately evict cached settings for a user."""
        with self._cache_lock:
            self._settings_cache.pop(user_id, None)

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
                f"Cloud Firestore unavailable in {settings.ENVIRONMENT} ({e}). Falling back to isolated in-memory store for dev/testing."
            )
            return None

    def list_credentials(self, user_id: str) -> list[dict[str, Any]]:
        """Fetch all encrypted credentials registered to the authenticated user (TTL cached)."""
        cached = self._get_cached_credentials(user_id)
        if cached is not None:
            return cached

        db = self._get_db()
        if db is not None:
            try:
                coll_ref = db.collection("users").document(user_id).collection("ai_credentials")
                docs = coll_ref.stream()
                results: list[dict[str, Any]] = []
                for doc in docs:
                    data = doc.to_dict()
                    if data:
                        results.append(_strip_plaintext_fields(data))
                self._set_cached_credentials(user_id, results)
                return copy.deepcopy(results)
            except Exception as e:
                logger.error(f"Firestore error listing credentials for user {user_id}: {e}")
                raise RuntimeError(f"Database error listing credentials: {e}") from e

        # In-memory storage for test/mock environments
        mem_results = [
            _strip_plaintext_fields(v)
            for (uid, _cid), v in self._memory_credentials.items()
            if uid == user_id
        ]
        self._set_cached_credentials(user_id, mem_results)
        return copy.deepcopy(mem_results)

    def get_credential(self, user_id: str, credential_id: str) -> dict[str, Any] | None:
        """Fetch a specific encrypted credential for the authenticated user."""
        cached = self._get_cached_credentials(user_id)
        if cached is not None:
            for item in cached:
                if item.get("credentialId") == credential_id:
                    return item

        db = self._get_db()
        if db is not None:
            try:
                doc_ref = (
                    db.collection("users")
                    .document(user_id)
                    .collection("ai_credentials")
                    .document(credential_id)
                )
                doc = doc_ref.get()
                if doc.exists:
                    data = doc.to_dict()
                    return copy.deepcopy(_strip_plaintext_fields(data)) if data else None
                return None
            except Exception as e:
                logger.error(
                    f"Firestore error fetching credential {credential_id} for user {user_id}: {e}"
                )
                raise RuntimeError(f"Database error fetching credential: {e}") from e

        rec = self._memory_credentials.get((user_id, credential_id))
        return copy.deepcopy(_strip_plaintext_fields(rec)) if rec else None

    def save_credential(
        self, user_id: str, credential_id: str, data: dict[str, Any]
    ) -> dict[str, Any]:
        """Save a new or updated encrypted credential record to Firestore and invalidate cache."""
        sanitized_data = _strip_plaintext_fields(data)

        db = self._get_db()
        if db is not None:
            try:
                # Ensure the parent user document exists so it is browsable in Firestore console
                user_doc_ref = db.collection("users").document(user_id)
                user_doc_ref.set(
                    {"userId": user_id, "updatedAt": sanitized_data.get("updatedAt")},
                    merge=True,
                )

                doc_ref = user_doc_ref.collection("ai_credentials").document(credential_id)
                doc_ref.set(sanitized_data)
                self.invalidate_credentials(user_id)
                logger.info(f"Persisted encrypted credential {credential_id} for user {user_id}")
                return copy.deepcopy(sanitized_data)
            except Exception as e:
                logger.error(
                    f"Firestore error saving credential {credential_id} for user {user_id}: {e}"
                )
                raise RuntimeError(f"Database error persisting credential: {e}") from e

        # Isolated in-memory fallback for test environments only
        self._memory_credentials[(user_id, credential_id)] = copy.deepcopy(sanitized_data)
        self.invalidate_credentials(user_id)
        return copy.deepcopy(sanitized_data)

    def delete_credential(self, user_id: str, credential_id: str) -> bool:
        """Delete an existing credential scoped strictly to the authenticated user and invalidate cache."""
        db = self._get_db()
        if db is not None:
            try:
                doc_ref = (
                    db.collection("users")
                    .document(user_id)
                    .collection("ai_credentials")
                    .document(credential_id)
                )
                doc = doc_ref.get()
                if not doc.exists:
                    self.invalidate_credentials(user_id)
                    return False
                doc_ref.delete()
                self.invalidate_credentials(user_id)
                logger.info(f"Deleted credential {credential_id} for user {user_id}")
                return True
            except Exception as e:
                logger.error(
                    f"Firestore error deleting credential {credential_id} for user {user_id}: {e}"
                )
                raise RuntimeError(f"Database error deleting credential: {e}") from e

        existed = (user_id, credential_id) in self._memory_credentials
        self._memory_credentials.pop((user_id, credential_id), None)
        self.invalidate_credentials(user_id)
        return existed

    def get_settings(self, user_id: str) -> dict[str, Any] | None:
        """Fetch AI routing and cost preferences for the authenticated user (TTL cached)."""
        hit, cached_data = self._get_cached_settings(user_id)
        if hit:
            return cached_data

        db = self._get_db()
        if db is not None:
            try:
                doc_ref = (
                    db.collection("users")
                    .document(user_id)
                    .collection("ai_settings")
                    .document("preferences")
                )
                doc = doc_ref.get()
                data = doc.to_dict() if doc.exists else None
                self._set_cached_settings(user_id, data)
                return copy.deepcopy(data)
            except Exception as e:
                logger.error(f"Firestore error fetching AI settings for user {user_id}: {e}")
                raise RuntimeError(f"Database error fetching AI settings: {e}") from e

        data = self._memory_settings.get(user_id)
        self._set_cached_settings(user_id, data)
        return copy.deepcopy(data)

    def save_settings(self, user_id: str, data: dict[str, Any]) -> dict[str, Any]:
        """Save AI preferences for the authenticated user and invalidate cache."""
        db = self._get_db()
        if db is not None:
            try:
                # Ensure parent user document exists in Firestore
                user_doc_ref = db.collection("users").document(user_id)
                user_doc_ref.set(
                    {"userId": user_id, "updatedAt": data.get("updatedAt")},
                    merge=True,
                )

                doc_ref = user_doc_ref.collection("ai_settings").document("preferences")
                # Overwrite entire preferences document so reset/removed routes are deleted
                doc_ref.set(data)
                self.invalidate_settings(user_id)
                logger.info(f"Persisted AI settings for user {user_id}")
                return copy.deepcopy(data)
            except Exception as e:
                logger.error(f"Firestore error saving AI settings for user {user_id}: {e}")
                raise RuntimeError(f"Database error persisting AI settings: {e}") from e

        # In-memory storage for test/mock environments (full replacement to support route removal)
        self._memory_settings[user_id] = copy.deepcopy(data)
        self.invalidate_settings(user_id)
        return copy.deepcopy(self._memory_settings[user_id])

    def clear_memory(self) -> None:
        """Clear in-memory storage and TTL caches (for testing)."""
        self._memory_credentials.clear()
        self._memory_settings.clear()
        with self._cache_lock:
            self._credentials_cache.clear()
            self._settings_cache.clear()


ai_credential_repo = AICredentialRepository()

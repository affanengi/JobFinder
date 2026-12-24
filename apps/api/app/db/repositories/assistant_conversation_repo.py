"""Firestore Repository for Assistant Conversations with a 10-message sliding window.

Stored in Firestore under: users/{uid}/ai_conversations/{convId}
Adheres to tenant isolation and maintains in-memory caching fallback.
"""

from datetime import UTC, datetime
import logging
from typing import Any, Optional

from app.db.firebase import get_firestore_client

logger = logging.getLogger("jobFinder.db.assistant_conversation_repo")

SLIDING_WINDOW_LIMIT = 10


class AssistantConversationRepository:
    """Manages conversational history for JobFinder AI Copilot."""

    def __init__(self):
        self._memory_cache: dict[str, dict[str, Any]] = {}

    def _cache_key(self, user_id: str, conversation_id: str) -> str:
        return f"{user_id}:{conversation_id}"

    def get_conversation(self, user_id: str, conversation_id: str) -> Optional[dict[str, Any]]:
        """Fetch conversation record ensuring tenant isolation."""
        cache_key = self._cache_key(user_id, conversation_id)
        if cache_key in self._memory_cache:
            return self._memory_cache[cache_key]

        try:
            client = get_firestore_client()
            if client:
                doc_ref = (
                    client.collection("users")
                    .document(user_id)
                    .collection("ai_conversations")
                    .document(conversation_id)
                )
                doc = doc_ref.get()
                if doc.exists:
                    data = doc.to_dict() or {}
                    self._memory_cache[cache_key] = data
                    return data
        except Exception as e:
            logger.error(f"Error fetching conversation {conversation_id} for user {user_id}: {e}")

        return None

    def get_messages(self, user_id: str, conversation_id: str) -> list[dict[str, Any]]:
        """Return the current sliding window messages (at most 10) for the conversation."""
        conv = self.get_conversation(user_id, conversation_id)
        if conv and "messages" in conv:
            return conv["messages"][-SLIDING_WINDOW_LIMIT:]
        return []

    def save_conversation(
        self,
        user_id: str,
        conversation_id: str,
        messages: list[dict[str, Any]],
        metadata: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        """Persist conversation with trimmed sliding window (max 10 messages)."""
        trimmed_messages = messages[-SLIDING_WINDOW_LIMIT:]
        now_iso = datetime.now(UTC).isoformat()

        record = {
            "conversationId": conversation_id,
            "userId": user_id,
            "messages": trimmed_messages,
            "updatedAt": now_iso,
            "metadata": metadata or {},
        }

        cache_key = self._cache_key(user_id, conversation_id)
        # If record previously existed, preserve createdAt
        prev = self._memory_cache.get(cache_key)
        if prev and "createdAt" in prev:
            record["createdAt"] = prev["createdAt"]
        else:
            record["createdAt"] = now_iso

        self._memory_cache[cache_key] = record

        try:
            client = get_firestore_client()
            if client:
                doc_ref = (
                    client.collection("users")
                    .document(user_id)
                    .collection("ai_conversations")
                    .document(conversation_id)
                )
                doc_ref.set(record)
                logger.info(f"Saved conversation {conversation_id} for user {user_id} ({len(trimmed_messages)} msgs)")
        except Exception as e:
            logger.error(f"Failed to persist conversation {conversation_id} to Firestore: {e}")

        return record

    def append_turn(
        self,
        user_id: str,
        conversation_id: str,
        user_message: str,
        assistant_reply: str,
        tool_calls: Optional[list[dict[str, Any]]] = None,
        context_chips: Optional[list[dict[str, Any]]] = None,
    ) -> list[dict[str, Any]]:
        """Append user and assistant messages, trim to 10, and persist."""
        existing = self.get_messages(user_id, conversation_id)
        now_iso = datetime.now(UTC).isoformat()

        user_entry = {
            "role": "user",
            "content": user_message,
            "timestamp": now_iso,
            "contextChips": context_chips or [],
        }
        assistant_entry = {
            "role": "assistant",
            "content": assistant_reply,
            "timestamp": now_iso,
            "toolCalls": tool_calls or [],
        }

        updated = existing + [user_entry, assistant_entry]
        self.save_conversation(user_id, conversation_id, updated)
        return updated[-SLIDING_WINDOW_LIMIT:]

    def clear_conversation(self, user_id: str, conversation_id: str) -> None:
        """Clear conversation history for the given conversation ID."""
        cache_key = self._cache_key(user_id, conversation_id)
        self._memory_cache.pop(cache_key, None)

        try:
            client = get_firestore_client()
            if client:
                (
                    client.collection("users")
                    .document(user_id)
                    .collection("ai_conversations")
                    .document(conversation_id)
                    .delete()
                )
        except Exception as e:
            logger.error(f"Error clearing conversation {conversation_id} for user {user_id}: {e}")

    def list_conversations(self, user_id: str, limit: int = 30) -> list[dict[str, Any]]:
        """List past conversations for the authenticated candidate with titles, snippets, and timestamps."""
        conv_map: dict[str, dict[str, Any]] = {}

        # 1. Fetch from Firestore if available
        try:
            client = get_firestore_client()
            if client:
                coll_ref = (
                    client.collection("users")
                    .document(user_id)
                    .collection("ai_conversations")
                )
                for doc in coll_ref.stream():
                    data = doc.to_dict() or {}
                    cid = data.get("conversationId") or doc.id
                    conv_map[cid] = data
        except Exception as e:
            logger.warning(f"Could not stream conversations from Firestore for user {user_id}: {e}")

        # 2. Merge in-memory cache
        prefix = f"{user_id}:"
        for key, record in self._memory_cache.items():
            if key.startswith(prefix):
                cid = record.get("conversationId") or key.split(":", 1)[1]
                conv_map[cid] = record

        # 3. Format conversation summaries
        summaries: list[dict[str, Any]] = []
        for cid, record in conv_map.items():
            msgs = record.get("messages", [])
            
            # Derive title from first user message
            title = "New Conversation"
            for m in msgs:
                if m.get("role") == "user" and m.get("content"):
                    raw_content = m.get("content", "").strip()
                    title = raw_content[:60] + ("..." if len(raw_content) > 60 else "")
                    break

            # Derive last message snippet
            last_msg_snippet = ""
            if msgs:
                last_m = msgs[-1]
                raw_last = (last_m.get("content") or "").strip()
                last_msg_snippet = raw_last[:80] + ("..." if len(raw_last) > 80 else "")

            created_at = record.get("createdAt") or record.get("updatedAt") or datetime.now(UTC).isoformat()
            updated_at = record.get("updatedAt") or created_at

            summaries.append({
                "conversation_id": cid,
                "title": title,
                "created_at": created_at,
                "updated_at": updated_at,
                "message_count": len(msgs),
                "last_message": last_msg_snippet,
            })

        # 4. Sort by updated_at descending
        summaries.sort(key=lambda s: s.get("updated_at", ""), reverse=True)
        return summaries[:limit]

    def delete_conversation(self, user_id: str, conversation_id: str) -> bool:
        """Permanently delete a conversation from cache and Firestore."""
        self.clear_conversation(user_id, conversation_id)
        return True


assistant_conversation_repo = AssistantConversationRepository()

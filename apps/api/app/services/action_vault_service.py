"""Action Vault & Atomic Execution Manager Service (Phase 3).

Manages:
1. Persistence of ActionIntents at users/{uid}/ai_actions/{action_id}.
2. Persistence of ApprovalTickets at users/{uid}/ai_approval_tickets/{ticket_id}.
3. Atomic transaction claiming: consumes single-use ticket, grants 60s worker lease,
   and increments monotonic fencing token.
4. Tenant isolation: all queries and mutations are strictly user-scoped.
"""

import asyncio
from datetime import UTC, datetime, timedelta
import logging
import uuid
from typing import Any, Optional

from app.db.firebase import get_firestore_client
from app.schemas.action_intent import (
    ActionCategory,
    ActionIntentDocument,
    ActionStatus,
    ApprovalTicketDocument,
)
from app.services.ticket_signer_service import (
    DEFAULT_TICKET_TTL_SECONDS,
    TicketSignerError,
    ticket_signer_service,
)

logger = logging.getLogger("jobFinder.ai.action_vault")

DEFAULT_WORKER_LEASE_SECONDS = 60.0  # 60s worker lease (V4 specification)


class ActionVaultError(Exception):
    """Base exception for Action Vault operations."""

    pass


class ActionNotFoundError(ActionVaultError):
    """Raised when ActionIntent is not found for the user."""

    pass


class TicketNotFoundError(ActionVaultError):
    """Raised when ApprovalTicket is not found for the user."""

    pass


class ActionAlreadyClaimedError(ActionVaultError):
    """Raised when an action is already in execution or claimed (HTTP 409 Conflict)."""

    pass


class TicketReplayError(ActionVaultError):
    """Raised when an already consumed ticket is replayed (HTTP 403 Forbidden)."""

    pass


class InvalidActionStateTransitionError(ActionVaultError):
    """Raised when an illegal lifecycle transition is attempted."""

    pass


class ActionVaultService:
    """Manages ActionIntent and ApprovalTicket lifecycle, persistence, and atomic claims."""

    def __init__(self):
        # In-memory storage for offline / testing / fallback
        self._memory_actions: dict[str, dict[str, Any]] = {}
        self._memory_tickets: dict[str, dict[str, Any]] = {}
        self._lock = asyncio.Lock()
        self._firestore_collection_group_available: bool = True

    def _action_key(self, user_id: str, action_id: str) -> str:
        return f"{user_id}:{action_id}"

    def _ticket_key(self, user_id: str, ticket_id: str) -> str:
        return f"{user_id}:{ticket_id}"

    # --- Staging & Creation ---

    async def stage_action(
        self,
        user_id: str,
        action_type: str,
        category: ActionCategory,
        summary: str,
        parameters: dict[str, Any],
        conversation_id: Optional[str] = None,
        truth_lock_grounded: bool = True,
        ttl_seconds: float = DEFAULT_TICKET_TTL_SECONDS,
    ) -> tuple[ActionIntentDocument, ApprovalTicketDocument, str]:
        """Stage a new action intent and mint a bound HMAC-SHA256 approval ticket."""
        action_id = f"act_{uuid.uuid4().hex}"
        params_hash = ticket_signer_service.compute_params_hash(parameters)

        ticket = ticket_signer_service.mint_ticket(
            action_id=action_id,
            user_id=user_id,
            parameters=parameters,
            ttl_seconds=ttl_seconds,
        )

        now_iso = datetime.now(UTC).isoformat()
        action = ActionIntentDocument(
            action_id=action_id,
            user_id=user_id,
            conversation_id=conversation_id,
            action_type=action_type,
            category=category,
            status=ActionStatus.STAGED,
            summary=summary,
            parameters=parameters,
            params_hash=params_hash,
            truth_lock_grounded=truth_lock_grounded,
            created_at=now_iso,
            updated_at=now_iso,
            expires_at=ticket.expires_at,
            audit_log=[
                {
                    "event": "ACTION_STAGED",
                    "timestamp": now_iso,
                    "ticket_id": ticket.ticket_id,
                }
            ],
        )

        # Persist action and ticket
        await self.save_action(action)
        await self.save_ticket(ticket)

        token_string = ticket_signer_service.serialize_ticket_token(ticket)
        logger.info(f"[ACTION_STAGED] Staged action={action_id} for user={user_id} (ticket={ticket.ticket_id})")
        return action, ticket, token_string

    # --- Persistence Helpers ---

    async def save_action(self, action: ActionIntentDocument) -> ActionIntentDocument:
        """Persist or update an ActionIntent document."""
        action.updated_at = datetime.now(UTC).isoformat()
        key = self._action_key(action.user_id, action.action_id)
        self._memory_actions[key] = action.model_dump(mode="json")

        try:
            client = get_firestore_client()
            if client:
                doc_ref = (
                    client.collection("users")
                    .document(action.user_id)
                    .collection("ai_actions")
                    .document(action.action_id)
                )
                doc_ref.set(action.model_dump(mode="json"))
        except Exception as e:
            logger.error(f"Error persisting action {action.action_id} to Firestore: {e}")

        return action

    async def save_ticket(self, ticket: ApprovalTicketDocument) -> ApprovalTicketDocument:
        """Persist or update an ApprovalTicket document."""
        key = self._ticket_key(ticket.user_id, ticket.ticket_id)
        self._memory_tickets[key] = ticket.model_dump(mode="json")

        try:
            client = get_firestore_client()
            if client:
                doc_ref = (
                    client.collection("users")
                    .document(ticket.user_id)
                    .collection("ai_approval_tickets")
                    .document(ticket.ticket_id)
                )
                doc_ref.set(ticket.model_dump(mode="json"))
        except Exception as e:
            logger.error(f"Error persisting ticket {ticket.ticket_id} to Firestore: {e}")

        return ticket

    async def get_action(self, user_id: str, action_id: str) -> Optional[ActionIntentDocument]:
        """Retrieve ActionIntent document ensuring user tenant isolation."""
        key = self._action_key(user_id, action_id)

        try:
            client = get_firestore_client()
            if client:
                doc_ref = (
                    client.collection("users")
                    .document(user_id)
                    .collection("ai_actions")
                    .document(action_id)
                )
                snapshot = doc_ref.get()
                if snapshot.exists:
                    data = snapshot.to_dict() or {}
                    action = ActionIntentDocument.model_validate(data)
                    self._memory_actions[key] = data
                    return action
        except Exception as e:
            logger.error(f"Error fetching action {action_id} from Firestore: {e}")

        cached = self._memory_actions.get(key)
        if cached:
            return ActionIntentDocument.model_validate(cached)
        return None

    async def get_ticket(self, user_id: str, ticket_id: str) -> Optional[ApprovalTicketDocument]:
        """Retrieve ApprovalTicket document ensuring user tenant isolation."""
        key = self._ticket_key(user_id, ticket_id)

        try:
            client = get_firestore_client()
            if client:
                doc_ref = (
                    client.collection("users")
                    .document(user_id)
                    .collection("ai_approval_tickets")
                    .document(ticket_id)
                )
                snapshot = doc_ref.get()
                if snapshot.exists:
                    data = snapshot.to_dict() or {}
                    ticket = ApprovalTicketDocument.model_validate(data)
                    self._memory_tickets[key] = data
                    return ticket
        except Exception as e:
            logger.error(f"Error fetching ticket {ticket_id} from Firestore: {e}")

        cached = self._memory_tickets.get(key)
        if cached:
            return ApprovalTicketDocument.model_validate(cached)
        return None

    # --- Atomic Single-Use Ticket Consumption & Execution Claim ---

    async def claim_action_for_execution(
        self,
        user_id: str,
        action_id: str,
        approval_ticket_token: str,
        worker_id: str,
        lease_duration_seconds: float = DEFAULT_WORKER_LEASE_SECONDS,
    ) -> tuple[ActionIntentDocument, ApprovalTicketDocument]:
        """Atomically validate ticket, consume ticket, grant worker lease, and increment fencing token.

        Guarantees:
        - Atomic execution: neither record mutates if any check fails.
        - Strict user and action binding.
        - Parameter hash match against stored approved parameters.
        - Monotonic fencing token increment.
        - 60-second worker lease.
        """
        # Parse ticket token
        try:
            ticket_id, supplied_sig = ticket_signer_service.parse_ticket_token(approval_ticket_token)
        except Exception as e:
            raise TicketSignerError(f"Malformed ticket token: {e}")

        async with self._lock:
            # 1. Fetch ticket
            ticket = await self.get_ticket(user_id, ticket_id)
            if not ticket:
                raise TicketNotFoundError(f"Approval ticket '{ticket_id}' not found for authenticated user.")

            # 2. Fetch action
            action = await self.get_action(user_id, action_id)
            if not action:
                raise ActionNotFoundError(f"Action '{action_id}' not found for authenticated user.")

            # 3. Check ticket state (single-use constraint)
            if ticket.status == "CONSUMED":
                logger.warning(f"[REPLAY_ATTEMPT] Replay detected for consumed ticket {ticket_id}")
                raise TicketReplayError("Approval ticket has already been consumed (single-use constraint).")

            # 4. Check action status
            if action.status in (ActionStatus.PENDING_EXECUTION, ActionStatus.EXECUTING):
                logger.warning(f"[CONFLICT_CLAIM] Action {action_id} already in execution by {action.worker_id}")
                raise ActionAlreadyClaimedError(
                    f"Action '{action_id}' is already being executed by another worker (status: {action.status})."
                )
            if action.status == ActionStatus.SUCCEEDED:
                raise ActionAlreadyClaimedError(f"Action '{action_id}' has already completed successfully.")
            if action.status not in (ActionStatus.STAGED, ActionStatus.MANUAL_REVIEW_REQUIRED):
                raise InvalidActionStateTransitionError(
                    f"Action '{action_id}' in status '{action.status}' is not eligible for execution claim."
                )

            # 5. Cryptographic signature and parameter verification
            ticket_signer_service.verify_ticket(
                ticket=ticket,
                expected_action_id=action_id,
                expected_user_id=user_id,
                current_parameters=action.parameters,
                supplied_signature=supplied_sig,
            )

            # 6. Atomic state mutation
            now_dt = datetime.now(UTC)
            now_iso = now_dt.isoformat()
            lease_expires = (now_dt + timedelta(seconds=lease_duration_seconds)).isoformat()

            # Mutate ticket: CONSUMED
            ticket.status = "CONSUMED"
            ticket.consumed_at = now_iso

            # Mutate action: PENDING_EXECUTION
            action.status = ActionStatus.PENDING_EXECUTION
            action.worker_id = worker_id
            action.lease_expires_at = lease_expires
            action.heartbeat_at = now_iso
            action.fencing_token += 1
            action.execution_started_at = now_iso
            action.updated_at = now_iso
            action.audit_log.append(
                {
                    "event": "ACTION_CLAIMED",
                    "worker_id": worker_id,
                    "fencing_token": action.fencing_token,
                    "lease_expires_at": lease_expires,
                    "timestamp": now_iso,
                }
            )

            # Commit both documents
            await self.save_ticket(ticket)
            await self.save_action(action)

        logger.info(
            f"[ACTION_CLAIMED] Action {action_id} claimed by worker {worker_id} "
            f"(token={action.fencing_token}, lease_until={lease_expires})"
        )
        return action, ticket

    # --- Query for Recovery Engine ---

    async def list_expired_actions(
        self,
        before_iso: str,
        limit: int = 50,
    ) -> list[ActionIntentDocument]:
        """Find actions in PENDING_EXECUTION or EXECUTING whose lease has expired before the specified UTC time."""
        expired_actions: list[ActionIntentDocument] = []

        if self._firestore_collection_group_available:
            try:
                client = get_firestore_client()
                if client:
                    from google.cloud.firestore_v1.base_query import FieldFilter

                    # Match the composite COLLECTION_GROUP index (status ASC, lease_expires_at ASC)
                    # so Firestore filters expired leases server-side before applying limit.
                    query = (
                        client.collection_group("ai_actions")
                        .where(filter=FieldFilter("status", "in", [ActionStatus.PENDING_EXECUTION.value, ActionStatus.EXECUTING.value]))
                        .where(filter=FieldFilter("lease_expires_at", "<=", before_iso))
                        .limit(limit)
                    )
                    for doc in query.stream():
                        data = doc.to_dict() or {}
                        lease_exp = data.get("lease_expires_at")
                        if lease_exp and lease_exp <= before_iso:
                            try:
                                expired_actions.append(ActionIntentDocument.model_validate(data))
                            except Exception as ve:
                                logger.warning(f"Error parsing expired action doc {doc.id}: {ve}")
                    return expired_actions
            except Exception as e:
                err_str = str(e)
                if (
                    "index" in err_str.lower()
                    or "400" in err_str
                    or "collection_group_asc" in err_str.lower()
                    or "FailedPrecondition" in type(e).__name__
                ):
                    self._firestore_collection_group_available = False
                    logger.info(
                        "[ACTION_VAULT] Firestore collection group index on 'ai_actions' not configured. "
                        "Silencing collection_group sweeps and using in-memory vault scan."
                    )
                else:
                    logger.error(f"Error querying expired actions from Firestore: {e}")

        # In-memory scan fallback
        async with self._lock:
            for data in self._memory_actions.values():
                status = data.get("status")
                lease_exp = data.get("lease_expires_at")
                if status in (ActionStatus.PENDING_EXECUTION.value, ActionStatus.EXECUTING.value):
                    if lease_exp and lease_exp <= before_iso:
                        try:
                            expired_actions.append(ActionIntentDocument.model_validate(data))
                        except Exception:
                            pass
                if len(expired_actions) >= limit:
                    break

        return expired_actions


action_vault_service = ActionVaultService()

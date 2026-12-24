"""Canonical ActionIntent and ApprovalTicket Schemas (Phase 3).

Adheres to V4 Architecture:
- 7 canonical statuses: STAGED, PENDING_EXECUTION, EXECUTING, SUCCEEDED, FAILED,
  UNCERTAIN_NEEDS_RECONCILIATION, MANUAL_REVIEW_REQUIRED.
- Monotonic fencing tokens and worker leasing fields.
- Cryptographic parameter binding and audit logging.
"""

from datetime import UTC, datetime
from enum import Enum
from typing import Any, Literal, Optional
from pydantic import BaseModel, ConfigDict, Field


class ActionStatus(str, Enum):
    """Canonical 7-status lifecycle for JobFinder AI actions."""

    STAGED = "STAGED"
    PENDING_EXECUTION = "PENDING_EXECUTION"
    EXECUTING = "EXECUTING"
    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"
    UNCERTAIN_NEEDS_RECONCILIATION = "UNCERTAIN_NEEDS_RECONCILIATION"
    MANUAL_REVIEW_REQUIRED = "MANUAL_REVIEW_REQUIRED"


class ActionCategory(str, Enum):
    """Categorization of staged action intents."""

    GMAIL = "GMAIL"
    CALENDAR = "CALENDAR"
    DRIVE = "DRIVE"
    INTERNAL = "INTERNAL"


VALID_ACTION_TRANSITIONS: dict[ActionStatus, set[ActionStatus]] = {
    ActionStatus.STAGED: {
        ActionStatus.PENDING_EXECUTION,
        ActionStatus.FAILED,
    },
    ActionStatus.PENDING_EXECUTION: {
        ActionStatus.EXECUTING,
        ActionStatus.STAGED,  # Safe reset before dispatch
        ActionStatus.FAILED,
        ActionStatus.UNCERTAIN_NEEDS_RECONCILIATION,
    },
    ActionStatus.EXECUTING: {
        ActionStatus.SUCCEEDED,
        ActionStatus.FAILED,
        ActionStatus.UNCERTAIN_NEEDS_RECONCILIATION,
        ActionStatus.MANUAL_REVIEW_REQUIRED,
    },
    ActionStatus.UNCERTAIN_NEEDS_RECONCILIATION: {
        ActionStatus.SUCCEEDED,
        ActionStatus.FAILED,
        ActionStatus.MANUAL_REVIEW_REQUIRED,
    },
    ActionStatus.MANUAL_REVIEW_REQUIRED: {
        ActionStatus.SUCCEEDED,
        ActionStatus.FAILED,
        ActionStatus.STAGED,
    },
    ActionStatus.SUCCEEDED: set(),  # Terminal state
    ActionStatus.FAILED: {ActionStatus.STAGED},  # Terminal unless fresh restaging
}


def is_valid_action_transition(from_status: ActionStatus, to_status: ActionStatus) -> bool:
    """Validate whether an action status transition is legally permitted."""
    if from_status == to_status:
        return True
    return to_status in VALID_ACTION_TRANSITIONS.get(from_status, set())


class ActionIntentDocument(BaseModel):
    """Authoritative persistent record of an ActionIntent stored at users/{uid}/ai_actions/{action_id}."""

    model_config = ConfigDict(populate_by_name=True)

    action_id: str
    user_id: str
    conversation_id: Optional[str] = None
    action_type: str  # e.g. "CREATE_EVENT", "SEND_EMAIL", "UPLOAD_RESUME"
    category: ActionCategory
    status: ActionStatus = ActionStatus.STAGED
    summary: str = ""
    parameters: dict[str, Any] = Field(default_factory=dict)
    params_hash: str  # SHA-256 hex digest of canonically serialized parameters
    truth_lock_grounded: bool = True

    # Timestamps (ISO 8601 UTC)
    created_at: str = Field(default_factory=lambda: datetime.now(UTC).isoformat())
    updated_at: str = Field(default_factory=lambda: datetime.now(UTC).isoformat())
    expires_at: str  # Ticket & Staged Intent expiry (default: created_at + 180s)

    # Worker Leasing & Fencing Tokens (Phase 3)
    worker_id: Optional[str] = None
    lease_expires_at: Optional[str] = None  # UTC ISO timestamp (lease TTL = 60s)
    heartbeat_at: Optional[str] = None  # UTC ISO timestamp (interval = 15s)
    fencing_token: int = 0  # Monotonically increasing counter per claim

    # Pre-Dispatch Boundary Commitment (Phase 3)
    external_call_initiated: bool = False
    execution_started_at: Optional[str] = None
    completed_at: Optional[str] = None

    # Error & Recovery Tracking
    last_error_category: Optional[str] = None
    failure_reason: Optional[str] = None
    safe_to_retry: bool = False
    provider_event_id: Optional[str] = None
    external_link: Optional[str] = None

    # Audit Trail
    audit_log: list[dict[str, Any]] = Field(default_factory=list)


class ApprovalTicketDocument(BaseModel):
    """Cryptographic single-use approval ticket stored at users/{uid}/ai_approval_tickets/{ticket_id}."""

    model_config = ConfigDict(populate_by_name=True)

    ticket_id: str
    action_id: str
    user_id: str
    params_hash: str
    signature: str  # HMAC-SHA256 hex digest
    issued_at: str = Field(default_factory=lambda: datetime.now(UTC).isoformat())
    expires_at: str  # Server-enforced 180s expiry
    consumed_at: Optional[str] = None
    status: Literal["ACTIVE", "CONSUMED", "EXPIRED", "REVOKED"] = "ACTIVE"
    version: str = "v1"
    purpose: str = "action_approval"


# --- API Request and Response DTOs ---

class StageActionRequest(BaseModel):
    """Request payload to stage a new action intent and mint an approval ticket."""

    model_config = ConfigDict(populate_by_name=True)

    action_type: str
    category: ActionCategory
    summary: str
    parameters: dict[str, Any] = Field(default_factory=dict)
    conversation_id: Optional[str] = None
    truth_lock_grounded: bool = True


class StageActionResponse(BaseModel):
    """Response returned upon successful action staging with approval ticket metadata."""

    model_config = ConfigDict(populate_by_name=True)

    action_id: str
    ticket_id: str
    approval_ticket: str  # Signed ticket token for execution authorization
    expires_at: str
    status: ActionStatus = ActionStatus.STAGED
    summary: str
    category: ActionCategory
    action_type: str
    parameters: dict[str, Any]


class ExecuteActionRequest(BaseModel):
    """Request payload to execute an approved action."""

    model_config = ConfigDict(populate_by_name=True)

    approval_ticket: str = Field(..., min_length=16, description="Cryptographic ticket token")


class ExecuteActionResponse(BaseModel):
    """Response returned from action execution."""

    model_config = ConfigDict(populate_by_name=True)

    action_id: str
    status: ActionStatus
    worker_id: Optional[str] = None
    fencing_token: int = 0
    provider_event_id: Optional[str] = None
    external_link: Optional[str] = None
    failure_reason: Optional[str] = None
    safe_to_retry: bool = False
    timestamp: str = Field(default_factory=lambda: datetime.now(UTC).isoformat())


class ActionDetailResponse(BaseModel):
    """Public detail response for an ActionIntent document."""

    model_config = ConfigDict(populate_by_name=True)

    action_id: str
    user_id: str
    conversation_id: Optional[str] = None
    action_type: str
    category: ActionCategory
    status: ActionStatus
    summary: str
    parameters: dict[str, Any]
    created_at: str
    updated_at: str
    expires_at: str
    worker_id: Optional[str] = None
    lease_expires_at: Optional[str] = None
    fencing_token: int = 0
    external_call_initiated: bool = False
    completed_at: Optional[str] = None
    failure_reason: Optional[str] = None
    safe_to_retry: bool = False
    provider_event_id: Optional[str] = None
    external_link: Optional[str] = None

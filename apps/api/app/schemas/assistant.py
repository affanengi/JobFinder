"""Pydantic schemas for JobFinder AI Assistant requests, responses, and tool executions."""

from datetime import datetime, timezone
from typing import Any, Literal, Optional
from pydantic import BaseModel, ConfigDict, Field


class ContextChipData(BaseModel):
    """Context chip passed from client representing active viewport state."""

    model_config = ConfigDict(populate_by_name=True)

    id: str
    type: Literal["ROUTE", "APPLICATION", "CONTACT", "FORM"]
    label: str
    icon: Optional[str] = None
    data: dict[str, Any] = Field(default_factory=dict)


class ToolCallExecutionDTO(BaseModel):
    """Telemetry and execution details of a tool call run during a chat turn."""

    model_config = ConfigDict(populate_by_name=True)

    tool_name: str
    arguments: dict[str, Any] = Field(default_factory=dict)
    status: Literal["running", "completed", "failed"] = "completed"
    summary: Optional[str] = None
    result: Optional[Any] = None


class AssistantChatRequest(BaseModel):
    """Inbound chat request from the floating copilot window."""

    model_config = ConfigDict(populate_by_name=True)

    conversation_id: str = Field(
        ...,
        description="Unique identifier for the conversation session (UUID or client-generated conv ID)",
    )
    message: str = Field(..., min_length=1, max_length=4000, description="User prompt text")
    context_chips: list[ContextChipData] = Field(
        default_factory=list,
        description="Active viewport context chips (job, contact, route) not dismissed by the user",
    )
    client_timestamp: Optional[str] = Field(
        default=None,
        description="Client-side ISO timestamp when the message was dispatched",
    )


class AssistantChatResponse(BaseModel):
    """Outbound chat response delivered to the floating copilot window."""

    model_config = ConfigDict(populate_by_name=True)

    conversation_id: str
    reply_text: str
    staged_action: Optional[dict[str, Any]] = Field(
        default=None,
        description="Optional staged action intent (e.g. Gmail draft or Calendar event) awaiting user confirmation",
    )
    tool_calls_executed: list[ToolCallExecutionDTO] = Field(
        default_factory=list,
        description="List of read-only grounding tools executed to answer the user query",
    )
    context_used: list[str] = Field(
        default_factory=list,
        description="Summary descriptions of candidate facts or context items used to ground the answer",
    )
    timestamp: str = Field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat(),
        description="UTC ISO timestamp of the completed turn",
    )


class ConversationSummaryDTO(BaseModel):
    """Metadata summary of a past assistant conversation."""

    model_config = ConfigDict(populate_by_name=True)

    conversation_id: str
    title: str
    created_at: str
    updated_at: str
    message_count: int
    last_message: Optional[str] = None


class ConversationListResponse(BaseModel):
    """List of past conversation summaries for user history drawer."""

    model_config = ConfigDict(populate_by_name=True)

    conversations: list[ConversationSummaryDTO]


class ConversationDetailMessageDTO(BaseModel):
    """Detailed chat message item inside a stored conversation."""

    model_config = ConfigDict(populate_by_name=True)

    role: str
    content: str
    timestamp: str
    tool_calls: list[dict[str, Any]] = Field(default_factory=list)
    context_chips: list[dict[str, Any]] = Field(default_factory=list)


class ConversationDetailResponse(BaseModel):
    """Full detail of a stored assistant conversation for reloading."""

    model_config = ConfigDict(populate_by_name=True)

    conversation_id: str
    messages: list[ConversationDetailMessageDTO]
    created_at: str
    updated_at: str

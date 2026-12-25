"""FastAPI Router for JobFinder AI Conversational Assistant & Action Vault (Phase 2 & 3)."""

import logging
import uuid
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request, status
from fastapi.responses import StreamingResponse

from app.core.auth import get_authenticated_user_id
from app.schemas.action_intent import (
    ActionDetailResponse,
    ExecuteActionRequest,
    ExecuteActionResponse,
    StageActionRequest,
    StageActionResponse,
)
from app.schemas.assistant import (
    AssistantChatRequest,
    AssistantChatResponse,
    ConversationDetailMessageDTO,
    ConversationDetailResponse,
    ConversationListResponse,
    ConversationSummaryDTO,
)
from app.db.repositories.assistant_conversation_repo import assistant_conversation_repo
from app.services.action_recovery_service import (
    StaleWorkerFencingError,
    action_recovery_service,
)
from app.services.action_vault_service import (
    ActionAlreadyClaimedError,
    ActionNotFoundError,
    ActionVaultError,
    TicketNotFoundError,
    TicketReplayError,
    action_vault_service,
)
from app.services.assistant_service import assistant_service
from app.services.ticket_signer_service import (
    TicketExpiredError,
    TicketSignerError,
    TicketTamperedError,
)

logger = logging.getLogger("jobFinder.api.v1.assistant")

router = APIRouter(prefix="/assistant", tags=["Assistant"])


# --- Phase 2: Conversational Chat Endpoint ---

@router.post(
    "/chat",
    response_model=AssistantChatResponse,
    status_code=status.HTTP_200_OK,
    summary="Execute an Assistant Conversational Turn",
    description="Processes user messages with Master Profile grounding, viewport chips, and read-only career tools.",
)
async def chat_turn(
    request: AssistantChatRequest,
    user_id: str = Depends(get_authenticated_user_id),
) -> AssistantChatResponse:
    """Execute a conversational assistant turn for the authenticated candidate."""
    try:
        response = await assistant_service.execute_chat_turn(
            user_id=user_id,
            request=request,
        )
        return response
    except Exception as e:
        logger.error(f"[ASSISTANT_API] Error processing chat turn for user {user_id}: {e}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Assistant service error: {str(e)}",
        )


@router.post(
    "/chat/stream",
    status_code=status.HTTP_200_OK,
    summary="Stream an Assistant Conversational Turn via SSE",
    description=(
        "Processes user messages with Master Profile grounding (or compact greeting fast-path) "
        "and streams status, token, tool_call, done, and error events over Server-Sent Events."
    ),
)
async def chat_turn_stream(
    payload: AssistantChatRequest,
    raw_request: Request,
    user_id: str = Depends(get_authenticated_user_id),
) -> StreamingResponse:
    """Stream a conversational assistant turn.

    Auth (Depends(get_authenticated_user_id)) and request validation (AssistantChatRequest)
    execute BEFORE StreamingResponse headers flush, returning standard HTTP 401/422 errors.
    """
    background_tasks = BackgroundTasks()

    def _schedule_persist(fn, **kwargs) -> None:
        def _safe_persist() -> None:
            try:
                fn(**kwargs)
            except Exception as err:
                logger.warning(f"[ASSISTANT_STREAM_PERSIST] Deferred persistence failed: {err}")

        background_tasks.add_task(_safe_persist)

    event_stream = assistant_service.execute_chat_turn_stream(
        user_id=user_id,
        request=payload,
        is_disconnected=raw_request.is_disconnected,
        on_persist=_schedule_persist,
    )

    return StreamingResponse(
        event_stream,
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
            "Connection": "keep-alive",
        },
        background=background_tasks,
    )


@router.get(
    "/conversations",
    response_model=ConversationListResponse,
    status_code=status.HTTP_200_OK,
    summary="List Past Assistant Conversations",
    description="Retrieve past conversation metadata summaries for user history drawer.",
)
async def list_conversations(
    user_id: str = Depends(get_authenticated_user_id),
) -> ConversationListResponse:
    """List recent conversation sessions for the authenticated user."""
    try:
        convs = assistant_conversation_repo.list_conversations(user_id=user_id, limit=30)
        items = [ConversationSummaryDTO.model_validate(c) for c in convs]
        return ConversationListResponse(conversations=items)
    except Exception as e:
        logger.error(f"[ASSISTANT_CONVERSATIONS] Error listing conversations for user {user_id}: {e}")
        return ConversationListResponse(conversations=[])


@router.get(
    "/conversations/{conversation_id}",
    response_model=ConversationDetailResponse,
    status_code=status.HTTP_200_OK,
    summary="Get Full Assistant Conversation Details",
    description="Load stored messages for resuming an existing chat session.",
)
async def get_conversation_detail(
    conversation_id: str,
    user_id: str = Depends(get_authenticated_user_id),
) -> ConversationDetailResponse:
    """Retrieve full messages for the specified conversation session."""
    try:
        conv = assistant_conversation_repo.get_conversation(user_id=user_id, conversation_id=conversation_id)
        if not conv:
            return ConversationDetailResponse(
                conversation_id=conversation_id,
                messages=[],
                created_at="",
                updated_at="",
            )

        messages_raw = conv.get("messages", [])
        detail_messages = [
            ConversationDetailMessageDTO(
                role=m.get("role", "assistant"),
                content=m.get("content", ""),
                timestamp=m.get("timestamp", ""),
                tool_calls=m.get("toolCalls") or m.get("tool_calls") or [],
                context_chips=m.get("contextChips") or m.get("context_chips") or [],
            )
            for m in messages_raw
        ]

        return ConversationDetailResponse(
            conversation_id=conversation_id,
            messages=detail_messages,
            created_at=conv.get("createdAt", ""),
            updated_at=conv.get("updatedAt", ""),
        )
    except Exception as e:
        logger.error(f"[ASSISTANT_CONVERSATION_DETAIL] Error loading conversation {conversation_id}: {e}")
        return ConversationDetailResponse(
            conversation_id=conversation_id,
            messages=[],
            created_at="",
            updated_at="",
        )


@router.delete(
    "/conversations/{conversation_id}",
    status_code=status.HTTP_200_OK,
    summary="Delete an Assistant Conversation",
)
async def delete_conversation(
    conversation_id: str,
    user_id: str = Depends(get_authenticated_user_id),
) -> dict[str, str]:
    """Delete a past conversation session."""
    assistant_conversation_repo.delete_conversation(user_id=user_id, conversation_id=conversation_id)
    return {"status": "deleted", "conversation_id": conversation_id}


# --- Phase 3: Action Vault & Execution Endpoints ---

@router.post(
    "/actions/stage",
    response_model=StageActionResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Stage an ActionIntent and Mint Approval Ticket",
    description="Validates parameters, records ActionIntent in STAGED status, and mints bound HMAC-SHA256 ticket.",
)
async def stage_action(
    request: StageActionRequest,
    user_id: str = Depends(get_authenticated_user_id),
) -> StageActionResponse:
    """Stage a candidate action and issue an ephemeral single-use approval ticket (180s TTL)."""
    try:
        action, ticket, token_string = await action_vault_service.stage_action(
            user_id=user_id,
            action_type=request.action_type,
            category=request.category,
            summary=request.summary,
            parameters=request.parameters,
            conversation_id=request.conversation_id,
            truth_lock_grounded=request.truth_lock_grounded,
        )
        return StageActionResponse(
            action_id=action.action_id,
            ticket_id=ticket.ticket_id,
            approval_ticket=token_string,
            expires_at=action.expires_at,
            status=action.status,
            summary=action.summary,
            category=action.category,
            action_type=action.action_type,
            parameters=action.parameters,
        )
    except TicketSignerError as tse:
        logger.error(f"[ACTION_STAGE_ERROR] Signing error: {tse}")
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=str(tse))
    except Exception as e:
        logger.error(f"[ACTION_STAGE_ERROR] Failed to stage action for user {user_id}: {e}", exc_info=True)
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Failed to stage action intent.")


@router.post(
    "/actions/{action_id}/execute",
    response_model=ExecuteActionResponse,
    status_code=status.HTTP_200_OK,
    summary="Execute Approved Action with Single-Use Ticket",
    description="Validates ticket, consumes ticket atomically, acquires worker lease, and commits pre-dispatch boundary.",
)
async def execute_action(
    action_id: str,
    request: ExecuteActionRequest,
    user_id: str = Depends(get_authenticated_user_id),
) -> ExecuteActionResponse:
    """Execute an approved action using single-use cryptographic approval ticket."""
    worker_id = f"worker_{uuid.uuid4().hex[:10]}"

    try:
        # 1. Atomic Ticket Consumption and Action Claim
        action, ticket = await action_vault_service.claim_action_for_execution(
            user_id=user_id,
            action_id=action_id,
            approval_ticket_token=request.approval_ticket,
            worker_id=worker_id,
        )

        # 2. Simulated Dispatcher (Phase 3 Neutral Boundary)
        completed_action = await action_recovery_service.execute_simulated_dispatch(
            user_id=user_id,
            action_id=action_id,
            worker_id=worker_id,
            fencing_token=action.fencing_token,
        )

        return ExecuteActionResponse(
            action_id=completed_action.action_id,
            status=completed_action.status,
            worker_id=completed_action.worker_id,
            fencing_token=completed_action.fencing_token,
            provider_event_id=completed_action.provider_event_id,
            external_link=completed_action.external_link,
            failure_reason=completed_action.failure_reason,
            safe_to_retry=completed_action.safe_to_retry,
        )

    except TicketNotFoundError as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e))
    except ActionNotFoundError as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e))
    except TicketReplayError as e:
        # Ticket already consumed
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(e))
    except (TicketExpiredError, TicketTamperedError) as e:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(e))
    except (ActionAlreadyClaimedError, StaleWorkerFencingError) as e:
        # Concurrent worker claim or conflict
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(e))
    except ActionVaultError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    except Exception as e:
        logger.error(f"[ACTION_EXECUTE_ERROR] Error executing action {action_id}: {e}", exc_info=True)
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=f"Execution error: {str(e)}")


@router.get(
    "/actions/{action_id}",
    response_model=ActionDetailResponse,
    status_code=status.HTTP_200_OK,
    summary="Get Action Status and Details",
    description="Retrieve authoritative action status, lifecycle timestamps, and execution result.",
)
async def get_action(
    action_id: str,
    user_id: str = Depends(get_authenticated_user_id),
) -> ActionDetailResponse:
    """Retrieve action intent details ensuring strict user tenant isolation."""
    action = await action_vault_service.get_action(user_id, action_id)
    if not action:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Action '{action_id}' not found for authenticated user.",
        )

    return ActionDetailResponse(
        action_id=action.action_id,
        user_id=action.user_id,
        conversation_id=action.conversation_id,
        action_type=action.action_type,
        category=action.category,
        status=action.status,
        summary=action.summary,
        parameters=action.parameters,
        created_at=action.created_at,
        updated_at=action.updated_at,
        expires_at=action.expires_at,
        worker_id=action.worker_id,
        lease_expires_at=action.lease_expires_at,
        fencing_token=action.fencing_token,
        external_call_initiated=action.external_call_initiated,
        completed_at=action.completed_at,
        failure_reason=action.failure_reason,
        safe_to_retry=action.safe_to_retry,
        provider_event_id=action.provider_event_id,
        external_link=action.external_link,
    )

"""Assistant Turn Orchestrator & Guardrail Service.

Enforces:
1. MAX_TOOL_CALLS_PER_TURN = 5
2. MAX_RECURSION_HOPS = 3
3. TOOL_TIMEOUT_SECONDS = 5.0
4. TOTAL_TURN_DEADLINE_SECONDS = 45.0
5. DuplicateToolInvocationDetected (cycle detection)
6. 10-message sliding window conversation persistence
7. Grounding in Master Profile and Level 1 read-only career tools
"""

import asyncio
from collections.abc import AsyncIterator, Awaitable
from datetime import UTC, datetime
import json
import logging
import re
import time
from typing import Any, Callable, Optional
import uuid

import anyio

from app.ai.hub.assistant_fallback_engine import (
    AssistantFallbackEngine,
    assistant_fallback_engine,
)
from app.schemas.assistant import (
    AssistantChatRequest,
    AssistantChatResponse,
    ToolCallExecutionDTO,
)
from app.ai.tools.career_read_tools import (
    CAREER_READ_TOOLS,
    execute_career_read_tool,
)
from app.db.repositories.assistant_conversation_repo import (
    AssistantConversationRepository,
    assistant_conversation_repo,
)
from app.services.assistant_context_service import (
    AssistantContextService,
    assistant_context_service,
)

logger = logging.getLogger("jobFinder.ai.assistant_service")

# Operational Guardrail Constants
MAX_TOOL_CALLS_PER_TURN = 5
MAX_RECURSION_HOPS = 3
INTERNAL_TOOL_TIMEOUT_SECONDS = 5.0
TOTAL_TURN_DEADLINE_SECONDS = 25.0


class DuplicateToolInvocationDetected(Exception):
    """Raised when an identical tool call with identical arguments is invoked more than once in a turn."""

    pass


class TurnGuardrailExceeded(Exception):
    """Raised when an operational guardrail (max tools, recursion hops, or turn deadline) is exceeded."""

    pass


def extract_tool_calls(text: str) -> list[dict[str, Any]]:
    """Parse tool call invocations from LLM output.

    Supports:
    ```tool_call
    {"tool_name": "...", "arguments": {...}}
    ```
    or
    ```json
    {"tool_name": "...", "arguments": {...}}
    ```
    or embedded {"tool_name": "...", "arguments": {...}} objects.
    """
    calls: list[dict[str, Any]] = []

    # 1. Search for fenced blocks
    fenced_patterns = [
        r"```tool_call\s*(\{.*?\})\s*```",
        r"```json\s*(\{\s*\"tool_name\".*?\})\s*```",
        r"```\s*(\{\s*\"tool_name\".*?\})\s*```",
    ]
    for pattern in fenced_patterns:
        matches = re.findall(pattern, text, re.DOTALL)
        for m in matches:
            try:
                parsed = json.loads(m.strip())
                if isinstance(parsed, dict) and "tool_name" in parsed:
                    calls.append(parsed)
            except Exception:
                pass

    if calls:
        return calls

    # 2. Search for direct JSON objects containing "tool_name"
    direct_match = re.search(r"(\{\s*\"tool_name\"\s*:\s*\"[^\"]+\"[^}]*\})", text, re.DOTALL)
    if direct_match:
        try:
            parsed = json.loads(direct_match.group(1))
            if isinstance(parsed, dict) and "tool_name" in parsed:
                calls.append(parsed)
        except Exception:
            pass

    return calls


def clean_llm_reply(text: str) -> str:
    """Clean fenced tool blocks or raw JSON invocations from final displayed user text."""
    cleaned = re.sub(r"```tool_call\s*\{.*?\}\s*```", "", text, flags=re.DOTALL)
    cleaned = re.sub(r"```json\s*\{\s*\"tool_name\".*?\}\s*```", "", cleaned, flags=re.DOTALL)
    cleaned = cleaned.strip()
    return cleaned if cleaned else text.strip()


def format_sse_event(event_type: str, data: dict[str, Any]) -> str:
    """Format a Server-Sent Event frame."""
    return f"event: {event_type}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


def _classify_stream_prefix(buffer: str) -> str:
    """Classify leading streamed text to prevent raw JSON tool-call tokens from leaking to UI.

    Returns:
      - "undecided": still need more characters (leading whitespace or partial fence/JSON prefix)
      - "tool_candidate": matches tool_call fence or raw {"tool_name" JSON; buffer full response
      - "streaming": clearly user-facing prose; flush immediately and stream live
    """
    stripped = buffer.lstrip()
    if not stripped:
        return "undecided"

    prefixes = ("```tool_call", "```json", '{\n"tool_name"', '{"tool_name"', "{ \"tool_name\"")
    for p in prefixes:
        if stripped.startswith(p):
            return "tool_candidate"
        if p.startswith(stripped):
            return "undecided"

    # Generic fenced block with opening brace on next line: ```\n{
    if stripped.startswith("```"):
        after = stripped[3:]
        if not after or after.isspace():
            return "undecided"
        after_stripped = after.lstrip()
        if after_stripped.startswith("{"):
            return "tool_candidate"
        return "streaming"

    if stripped.startswith("{"):
        # Short brace prefix before we can tell whether it's tool_name
        if len(stripped) < 16 and "tool_name".startswith(stripped[1:].lstrip().lstrip('"')):
            return "undecided"
        if '"tool_name"' in stripped[:40]:
            return "tool_candidate"

    return "streaming"


class AssistantService:
    """Orchestrates multi-turn chat, context hydration, tool execution, and guardrails."""

    def __init__(
        self,
        fallback_engine: Optional[AssistantFallbackEngine] = None,
        context_service: Optional[AssistantContextService] = None,
        conversation_repo: Optional[AssistantConversationRepository] = None,
    ):
        self.fallback_engine = fallback_engine or assistant_fallback_engine
        self.context_service = context_service or assistant_context_service
        self.conversation_repo = conversation_repo or assistant_conversation_repo

    async def execute_chat_turn(
        self,
        user_id: str,
        request: AssistantChatRequest,
        enforce_turn_deadline: float = TOTAL_TURN_DEADLINE_SECONDS,
        max_tool_calls: int = MAX_TOOL_CALLS_PER_TURN,
        max_hops: int = MAX_RECURSION_HOPS,
        tool_timeout: float = INTERNAL_TOOL_TIMEOUT_SECONDS,
        raise_on_duplicate_tool: bool = False,
    ) -> AssistantChatResponse:
        """Execute a complete conversational assistant turn adhering to all Phase 2 guardrails."""
        turn_start_time = time.time()
        deadline_time = turn_start_time + enforce_turn_deadline

        # 2. Select compact greeting prompt or full grounded prompt (WS-B.4, offloaded off event loop)
        system_prompt, context_tags, prompt_mode = await anyio.to_thread.run_sync(
            self.context_service.build_prompt_for_message,
            user_id,
            request.message,
            request.context_chips,
        )

        # 1. Load conversation sliding window (last 10 messages) for grounded turns only
        history = (
            []
            if prompt_mode == "greeting"
            else await anyio.to_thread.run_sync(
                self.conversation_repo.get_messages, user_id, request.conversation_id
            )
        )

        # 3. Enforce 12,000-token context budget
        budgeted_history = self.context_service.enforce_context_budget(
            system_prompt=system_prompt,
            history_messages=history,
            user_message=request.message,
        )

        # Format prompt with sliding window history
        history_prompts: list[str] = []
        for msg in budgeted_history:
            role = "User" if msg.get("role") == "user" else "Assistant"
            content = msg.get("content", "")
            history_prompts.append(f"{role}: {content}")

        history_context = "\n".join(history_prompts)
        if history_context:
            current_prompt = f"### Recent Conversation History:\n{history_context}\n\nUser: {request.message}"
        else:
            current_prompt = f"User: {request.message}"

        # 4. Turn execution loop with guardrails
        tool_calls_executed: list[ToolCallExecutionDTO] = []
        seen_tool_signatures: set[str] = set()
        hops = 0
        final_reply = ""
        last_model_used = "unknown"

        while hops < max_hops:
            # Check remaining turn deadline
            remaining_time = deadline_time - time.time()
            if remaining_time <= 1.0:
                logger.warning(f"[ASSISTANT_SERVICE] Turn deadline ({enforce_turn_deadline}s) reached")
                if not final_reply:
                    final_reply = (
                        "I was unable to complete all operations before the request deadline. "
                        "Here is what I found so far."
                    )
                break

            # Execute LLM generation
            exec_res = await self.fallback_engine.execute_turn(
                prompt=current_prompt,
                system_instruction=system_prompt,
                user_id=user_id,
                total_deadline_seconds=remaining_time,
            )
            last_model_used = getattr(exec_res, "model_used", None) or last_model_used

            llm_text = getattr(exec_res, "text", None) or getattr(exec_res, "content", "")
            detected_calls = extract_tool_calls(llm_text)

            # If no tool calls requested, we have the final assistant reply
            if not detected_calls:
                final_reply = llm_text
                break

            # Process requested tool calls
            hop_executed_any = False
            for call_obj in detected_calls:
                # Guardrail: Max tool calls per turn
                if len(tool_calls_executed) >= max_tool_calls:
                    logger.warning(f"[ASSISTANT_SERVICE] Max tool calls limit ({max_tool_calls}) reached")
                    final_reply = clean_llm_reply(llm_text)
                    if not final_reply:
                        final_reply = "I retrieved as much information as allowed by the operational limit."
                    break

                tool_name = call_obj.get("tool_name", "")
                arguments = call_obj.get("arguments", {})
                canonical_args = json.dumps(arguments, sort_keys=True)
                call_sig = f"{tool_name}:{canonical_args}"

                # Guardrail: Duplicate tool invocation detection (cycle detection)
                if call_sig in seen_tool_signatures:
                    logger.warning(f"[ASSISTANT_SERVICE] Duplicate tool invocation detected: {call_sig}")
                    if raise_on_duplicate_tool:
                        raise DuplicateToolInvocationDetected(
                            f"Duplicate tool call detected for '{tool_name}' with arguments: {canonical_args}"
                        )
                    # Safe degradation: append cycle warning and synthesize response
                    tool_result = {
                        "error": "DuplicateToolInvocationDetected",
                        "message": f"Tool '{tool_name}' was already invoked with identical arguments in this turn.",
                    }
                    tool_calls_executed.append(
                        ToolCallExecutionDTO(
                            tool_name=tool_name,
                            arguments=arguments,
                            status="failed",
                            summary="Duplicate tool call aborted by cycle detector",
                            result=tool_result,
                        )
                    )
                    final_reply = clean_llm_reply(llm_text)
                    break

                seen_tool_signatures.add(call_sig)

                # Execute tool with internal timeout (5.0s)
                try:
                    tool_res = await asyncio.wait_for(
                        asyncio.to_thread(execute_career_read_tool, user_id, tool_name, arguments),
                        timeout=tool_timeout,
                    )
                    status_val = "completed" if not tool_res.get("error") else "failed"
                    summary_val = f"Queried {tool_name} successfully" if status_val == "completed" else tool_res.get("error")
                except asyncio.TimeoutError:
                    tool_res = {"error": f"Internal tool timeout exceeded ({tool_timeout}s)"}
                    status_val = "failed"
                    summary_val = f"Tool timeout exceeded ({tool_timeout}s)"

                tool_calls_executed.append(
                    ToolCallExecutionDTO(
                        tool_name=tool_name,
                        arguments=arguments,
                        status=status_val,
                        summary=summary_val,
                        result=tool_res,
                    )
                )
                hop_executed_any = True

                # Feed observation back into prompt for next turn
                obs_text = json.dumps(tool_res)
                current_prompt += f"\n\nObservation [{tool_name}]: {obs_text}\nBased on this, proceed to answer the user."

            hops += 1

            if len(tool_calls_executed) >= max_tool_calls:
                break

            if not hop_executed_any:
                final_reply = clean_llm_reply(llm_text)
                break

        if not final_reply:
            final_reply = (
                "I have retrieved your career records. Let me know if you would like me to summarize or explore further."
            )

        # 5. Persist turn into sliding window (saving at most 10 messages)
        await anyio.to_thread.run_sync(
            lambda: self.conversation_repo.append_turn(
                user_id=user_id,
                conversation_id=request.conversation_id,
                user_message=request.message,
                assistant_reply=final_reply,
                tool_calls=[t.model_dump() for t in tool_calls_executed],
                context_chips=[c.model_dump() for c in request.context_chips],
            )
        )

        total_ms = (time.time() - turn_start_time) * 1000
        logger.info(
            f"[ASSISTANT_TIMING] conv={request.conversation_id} ttft=n/a total={total_ms:.1f}ms "
            f"model={last_model_used} hops={max(1, hops)} mode={prompt_mode}"
        )

        return AssistantChatResponse(
            conversation_id=request.conversation_id,
            reply_text=final_reply,
            staged_action=None,  # Strictly Phase 3+ (Level 3 write mutations)
            tool_calls_executed=tool_calls_executed,
            context_used=context_tags,
        )

    async def execute_chat_turn_stream(
        self,
        user_id: str,
        request: AssistantChatRequest,
        is_disconnected: Optional[Callable[[], Awaitable[bool]]] = None,
        on_persist: Optional[Callable[..., None]] = None,
        enforce_turn_deadline: float = TOTAL_TURN_DEADLINE_SECONDS,
        max_tool_calls: int = MAX_TOOL_CALLS_PER_TURN,
        max_hops: int = MAX_RECURSION_HOPS,
        tool_timeout: float = INTERNAL_TOOL_TIMEOUT_SECONDS,
    ) -> AsyncIterator[str]:
        """Execute a streaming assistant turn yielding SSE frames (status/token/tool_call/done/error)."""
        turn_start_time = time.time()
        deadline_time = turn_start_time + enforce_turn_deadline

        # Generate IDs BEFORE emitting event: done (Wave 2 watchout)
        conversation_id = request.conversation_id or f"conv_{uuid.uuid4().hex[:12]}"
        message_id = f"msg_{uuid.uuid4().hex[:12]}"
        operation_id = f"op_assistant_{uuid.uuid4().hex[:10]}"

        async def _disconnected() -> bool:
            if is_disconnected is None:
                return False
            try:
                return await is_disconnected()
            except Exception:
                return False

        # 1. Select compact greeting prompt or full grounded prompt (WS-B.4, offloaded off event loop)
        system_prompt, context_tags, prompt_mode = await anyio.to_thread.run_sync(
            self.context_service.build_prompt_for_message,
            user_id,
            request.message,
            request.context_chips,
        )

        history = (
            []
            if prompt_mode == "greeting"
            else await anyio.to_thread.run_sync(
                self.conversation_repo.get_messages, user_id, conversation_id
            )
        )
        budgeted_history = self.context_service.enforce_context_budget(
            system_prompt=system_prompt,
            history_messages=history,
            user_message=request.message,
        )
        history_prompts = [
            f"{'User' if m.get('role') == 'user' else 'Assistant'}: {m.get('content', '')}"
            for m in budgeted_history
        ]
        history_context = "\n".join(history_prompts)
        current_prompt = (
            f"### Recent Conversation History:\n{history_context}\n\nUser: {request.message}"
            if history_context
            else f"User: {request.message}"
        )

        tool_calls_executed: list[ToolCallExecutionDTO] = []
        seen_tool_signatures: set[str] = set()
        hops = 0
        final_reply = ""
        model_used = "unknown"
        first_ui_ttft_ms: Optional[float] = None
        emitted_ui_tokens = False

        yield format_sse_event("status", {"phase": "routing", "label": "Thinking..."})

        try:
            while hops < max_hops:
                if await _disconnected():
                    return

                remaining_time = deadline_time - time.time()
                if remaining_time <= 1.0:
                    if not final_reply:
                        final_reply = (
                            "I was unable to complete all operations before the request deadline. "
                            "Here is what I found so far."
                        )
                        if not emitted_ui_tokens:
                            yield format_sse_event("token", {"delta": final_reply})
                            emitted_ui_tokens = True
                    break

                # Greeting mode streams straight through with zero tool-call buffering.
                stream_mode = "streaming" if prompt_mode == "greeting" else "undecided"
                leading_buf = ""
                hop_text = ""
                midstream_failed = False

                async for evt in self.fallback_engine.execute_turn_stream(
                    prompt=current_prompt,
                    system_instruction=system_prompt,
                    user_id=user_id,
                    total_deadline_seconds=remaining_time,
                    operation_id=operation_id,
                    prompt_mode=prompt_mode,
                    is_disconnected=is_disconnected,
                ):
                    if await _disconnected():
                        return

                    etype = evt.get("type")
                    if etype == "status":
                        yield format_sse_event(
                            "status",
                            {
                                "phase": evt.get("phase", "routing"),
                                "label": evt.get("label", "Routing..."),
                            },
                        )
                    elif etype == "token":
                        delta = evt.get("delta", "")
                        if not delta:
                            continue
                        if stream_mode == "streaming":
                            if first_ui_ttft_ms is None:
                                first_ui_ttft_ms = (time.time() - turn_start_time) * 1000
                            emitted_ui_tokens = True
                            yield format_sse_event("token", {"delta": delta})
                        elif stream_mode == "tool_candidate":
                            leading_buf += delta
                        else:
                            leading_buf += delta
                            decision = _classify_stream_prefix(leading_buf)
                            if decision == "streaming":
                                stream_mode = "streaming"
                                if first_ui_ttft_ms is None:
                                    first_ui_ttft_ms = (time.time() - turn_start_time) * 1000
                                emitted_ui_tokens = True
                                yield format_sse_event("token", {"delta": leading_buf})
                                leading_buf = ""
                            elif decision == "tool_candidate":
                                stream_mode = "tool_candidate"
                    elif etype == "midstream_error":
                        midstream_failed = True
                        yield format_sse_event(
                            "error",
                            {
                                "code": evt.get("code", "MIDSTREAM_ERROR"),
                                "message": evt.get(
                                    "message", "The response stream was interrupted. Please try again."
                                ),
                            },
                        )
                        break
                    elif etype == "complete":
                        res = evt["result"]
                        hop_text = getattr(res, "text", "") or ""
                        model_used = getattr(res, "model_used", None) or model_used
                        if first_ui_ttft_ms is None and evt.get("ttft_ms") is not None:
                            first_ui_ttft_ms = evt["ttft_ms"]

                if midstream_failed or await _disconnected():
                    return

                # If we were still undecided at stream end, inspect buffer for tool calls
                if stream_mode == "undecided" and leading_buf:
                    hop_text = hop_text or leading_buf

                detected_calls = [] if prompt_mode == "greeting" else extract_tool_calls(hop_text)

                if not detected_calls:
                    cleaned_reply = clean_llm_reply(hop_text) if stream_mode == "tool_candidate" else hop_text
                    if not emitted_ui_tokens and cleaned_reply:
                        if first_ui_ttft_ms is None:
                            first_ui_ttft_ms = (time.time() - turn_start_time) * 1000
                        yield format_sse_event("token", {"delta": cleaned_reply})
                        emitted_ui_tokens = True
                    elif stream_mode == "undecided" and leading_buf and not emitted_ui_tokens:
                        yield format_sse_event("token", {"delta": leading_buf})
                        emitted_ui_tokens = True
                    final_reply = cleaned_reply or leading_buf
                    hops += 1
                    break

                # Execute buffered tool calls without ever streaming raw JSON to the UI
                hop_executed_any = False
                for call_obj in detected_calls:
                    if len(tool_calls_executed) >= max_tool_calls:
                        final_reply = clean_llm_reply(hop_text) or (
                            "I retrieved as much information as allowed by the operational limit."
                        )
                        break

                    tool_name = call_obj.get("tool_name", "")
                    arguments = call_obj.get("arguments", {})
                    canonical_args = json.dumps(arguments, sort_keys=True)
                    call_sig = f"{tool_name}:{canonical_args}"

                    if call_sig in seen_tool_signatures:
                        tool_result = {
                            "error": "DuplicateToolInvocationDetected",
                            "message": f"Tool '{tool_name}' was already invoked with identical arguments in this turn.",
                        }
                        dto = ToolCallExecutionDTO(
                            tool_name=tool_name,
                            arguments=arguments,
                            status="failed",
                            summary="Duplicate tool call aborted by cycle detector",
                            result=tool_result,
                        )
                        tool_calls_executed.append(dto)
                        yield format_sse_event(
                            "tool_call",
                            {"tool_name": tool_name, "status": "failed", "summary": dto.summary},
                        )
                        final_reply = clean_llm_reply(hop_text)
                        break

                    seen_tool_signatures.add(call_sig)
                    yield format_sse_event(
                        "tool_call",
                        {
                            "tool_name": tool_name,
                            "status": "running",
                            "summary": f"Running {tool_name}...",
                        },
                    )

                    try:
                        tool_res = await asyncio.wait_for(
                            asyncio.to_thread(execute_career_read_tool, user_id, tool_name, arguments),
                            timeout=tool_timeout,
                        )
                        status_val = "completed" if not tool_res.get("error") else "failed"
                        summary_val = (
                            f"Queried {tool_name} successfully"
                            if status_val == "completed"
                            else str(tool_res.get("error"))
                        )
                    except TimeoutError:
                        tool_res = {"error": f"Internal tool timeout exceeded ({tool_timeout}s)"}
                        status_val = "failed"
                        summary_val = f"Tool timeout exceeded ({tool_timeout}s)"

                    dto = ToolCallExecutionDTO(
                        tool_name=tool_name,
                        arguments=arguments,
                        status=status_val,
                        summary=summary_val,
                        result=tool_res,
                    )
                    tool_calls_executed.append(dto)
                    yield format_sse_event(
                        "tool_call",
                        {"tool_name": tool_name, "status": status_val, "summary": summary_val},
                    )
                    hop_executed_any = True
                    current_prompt += (
                        f"\n\nObservation [{tool_name}]: {json.dumps(tool_res)}\n"
                        "Based on this, proceed to answer the user."
                    )

                hops += 1
                if len(tool_calls_executed) >= max_tool_calls or not hop_executed_any:
                    break

            if not final_reply:
                final_reply = (
                    "I have retrieved your career records. Let me know if you would like me to summarize or explore further."
                )
                if not emitted_ui_tokens:
                    yield format_sse_event("token", {"delta": final_reply})

            # Schedule non-blocking post-stream persistence (FastAPI BackgroundTasks when supplied)
            persist_kwargs = {
                "user_id": user_id,
                "conversation_id": conversation_id,
                "user_message": request.message,
                "assistant_reply": final_reply,
                "tool_calls": [t.model_dump() for t in tool_calls_executed],
                "context_chips": [c.model_dump() for c in request.context_chips],
            }
            if on_persist is not None:
                on_persist(self.conversation_repo.append_turn, **persist_kwargs)
            else:
                await anyio.to_thread.run_sync(
                    lambda: self.conversation_repo.append_turn(**persist_kwargs)
                )

            total_ms = (time.time() - turn_start_time) * 1000
            ttft_rounded = round(first_ui_ttft_ms, 2) if first_ui_ttft_ms is not None else None
            ttft_log = f"{ttft_rounded:.1f}" if ttft_rounded is not None else "n/a"
            logger.info(
                f"[ASSISTANT_TIMING] conv={conversation_id} ttft={ttft_log}ms total={total_ms:.1f}ms "
                f"model={model_used} hops={max(1, hops)} mode={prompt_mode}"
            )

            yield format_sse_event(
                "done",
                {
                    "conversation_id": conversation_id,
                    "message_id": message_id,
                    "reply_text": final_reply,
                    "tool_calls_executed": [t.model_dump() for t in tool_calls_executed],
                    "context_used": context_tags,
                    "model_used": model_used,
                    "ttft_ms": ttft_rounded,
                    "total_ms": round(total_ms, 2),
                    "mode": prompt_mode,
                },
            )
        except asyncio.CancelledError:
            logger.info(f"[ASSISTANT_STREAM] Stream cancelled for conv={conversation_id}")
            raise
        except Exception as exc:
            logger.error(f"[ASSISTANT_STREAM] Error for user {user_id}: {exc.__class__.__name__}")
            yield format_sse_event(
                "error",
                {
                    "code": exc.__class__.__name__,
                    "message": "Unable to complete your request right now. Please try again.",
                },
            )


assistant_service = AssistantService()

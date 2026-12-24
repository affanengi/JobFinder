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
from datetime import UTC, datetime
import json
import logging
import re
import time
from typing import Any, Optional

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
TOTAL_TURN_DEADLINE_SECONDS = 45.0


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

        # 1. Load conversation sliding window (last 10 messages)
        history = self.conversation_repo.get_messages(user_id, request.conversation_id)

        # 2. Build grounded system prompt & identify context used
        system_prompt, context_tags = self.context_service.build_system_prompt(
            user_id, request.context_chips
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
        self.conversation_repo.append_turn(
            user_id=user_id,
            conversation_id=request.conversation_id,
            user_message=request.message,
            assistant_reply=final_reply,
            tool_calls=[t.model_dump() for t in tool_calls_executed],
            context_chips=[c.model_dump() for c in request.context_chips],
        )

        return AssistantChatResponse(
            conversation_id=request.conversation_id,
            reply_text=final_reply,
            staged_action=None,  # Strictly Phase 3+ (Level 3 write mutations)
            tool_calls_executed=tool_calls_executed,
            context_used=context_tags,
        )


assistant_service = AssistantService()

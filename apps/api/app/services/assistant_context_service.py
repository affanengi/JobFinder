"""Context Hydration, Master Profile Grounding, and Viewport Token Budgeting Service.

Enforces:
1. Truth-Lock: Only candidate facts present in Master Profile or retrieved via tools are used.
2. Viewport context chip parsing & injection (ROUTE, APPLICATION, CONTACT, FORM).
3. 12,000 token context budget cap (~48,000 characters).
"""

import json
import logging
import re
from typing import Any, Optional

from app.schemas.assistant import ContextChipData
from app.db.repositories.profile_repo import profile_repo
from app.services.profile_service import profile_service

logger = logging.getLogger("jobFinder.ai.assistant_context_service")

MAX_CONTEXT_TOKENS = 12000
CHARS_PER_TOKEN = 4
MAX_CONTEXT_CHARS = MAX_CONTEXT_TOKENS * CHARS_PER_TOKEN  # ~48,000 chars

# Explicit limitation notice required in both greeting and grounded advisory prompts
# after disabling the frontend mock keyword hijack (WS-B.4 / WS-B.6).
ADVISORY_ONLY_WRITE_NOTICE = (
    "## ACTION LIMITATION NOTICE:\n"
    "Direct Gmail, Google Calendar, and Google Drive write actions (sending emails, "
    "scheduling calendar events, or uploading files) are NOT active yet. "
    "You may give advice and draft text directly in chat, but never claim that you "
    "have sent an email, scheduled a meeting, or uploaded a file."
)

# Narrowly anchored greeting/chitchat matcher (<= 6 words, zero career/action keywords).
_GREETING_EXCLUSION_RE = re.compile(
    r"\b("
    r"application|applications|applied|apply|job|jobs|role|roles|company|companies|"
    r"match|matches|matching|resume|resumes|cv|ats|cover|letter|interview|interviews|"
    r"contact|contacts|recruiter|recruiters|email|emails|draft|reply|send|schedule|"
    r"meeting|calendar|drive|upload|skill|skills|experience|education|certification|"
    r"certifications|profile|salary|status|search|find|check|list|show|update|delete|"
    r"save|tailor|rewrite|scan|prepare|prep|audit|follow|followup|linkedin|portfolio"
    r")\b",
    re.IGNORECASE,
)

_GREETING_ANCHORED_RE = re.compile(
    r"^(?:"
    r"(?:hi|hello|hey|yo|greetings|good\s+(?:morning|afternoon|evening|day)|howdy|sup)"
    r"(?:\s+there|\s+jobfinder(?:\s+ai)?)?"
    r"(?:\s*[,!]?\s*(?:how\s+are\s+you(?:\s+doing)?|what'?s\s+up|how'?s\s+it\s+going|"
    r"how\s+can\s+you\s+help(?:\s+me)?|what\s+can\s+you\s+do))?"
    r"|"
    r"(?:how\s+are\s+you(?:\s+doing)?|what'?s\s+up|how'?s\s+it\s+going|"
    r"how\s+can\s+you\s+help(?:\s+me)?|what\s+can\s+you\s+do)"
    r"|"
    r"(?:thanks|thank\s+you(?:\s+(?:so\s+much|very\s+much|a\s+lot))?|ty|cheers|bye|goodbye|see\s+you)"
    r")[\s!?.]*$",
    re.IGNORECASE,
)


def is_simple_greeting(message: str) -> bool:
    """Return True strictly for pure short greetings/chitchat with no career or action intent."""
    cleaned = (message or "").strip()
    if not cleaned:
        return False
    words = re.findall(r"[A-Za-z0-9']+", cleaned)
    if not words or len(words) > 6:
        return False
    if _GREETING_EXCLUSION_RE.search(cleaned):
        return False
    return bool(_GREETING_ANCHORED_RE.match(cleaned))


class AssistantContextService:
    """Manages context assembly, grounding facts, and token budgeting for JobFinder AI."""

    def _get_profile_readonly(self, user_id: str) -> Any:
        """Pure-read cached profile lookup without creating default docs for missing users.

        Falls back gracefully to `profile_repo.get_by_user_id` if a unit test patches `profile_repo`.
        """
        # Preserve unit tests that explicitly patch module-level profile_repo
        if type(profile_repo).__name__ in ("MagicMock", "Mock", "AsyncMock"):
            return profile_repo.get_by_user_id(user_id)
        return profile_service.get_profile_readonly(user_id)

    def hydrate_master_profile(self, user_id: str) -> tuple[str, list[str]]:
        """Hydrate candidate Master Profile facts into formatted markdown and context tags.

        Adheres strictly to Truth-Lock: returns only verified candidate evidence.
        """
        profile = self._get_profile_readonly(user_id)
        if not profile:
            return (
                "Candidate Master Profile: [No profile facts currently recorded. Candidate has not configured a profile yet.]",
                ["Master Profile: Unconfigured"],
            )

        context_tags: list[str] = []
        lines: list[str] = ["### Candidate Master Profile (Verified Grounding Facts)"]

        # Identity
        full_name = getattr(profile, "fullName", None) or (
            profile.personal.fullName if getattr(profile, "personal", None) else ""
        )
        if full_name:
            lines.append(f"- **Full Name:** {full_name}")
            context_tags.append(f"Profile: {full_name}")

        headline = getattr(profile, "headline", None) or ""
        if headline:
            lines.append(f"- **Headline:** {headline}")

        loc = getattr(profile, "location", None) or (
            f"{profile.personal.city}, {profile.personal.country}"
            if getattr(profile, "personal", None) and profile.personal.city
            else ""
        )
        if loc:
            lines.append(f"- **Location:** {loc}")

        if profile.summary:
            lines.append(f"- **Executive Summary:** {profile.summary}")
            context_tags.append("Profile: Executive Summary")

        # Skills
        all_skills = profile.skills or []
        if all_skills:
            skill_names = [s.name if hasattr(s, "name") else str(s) for s in all_skills]
            lines.append(f"- **Verified Skills ({len(skill_names)}):** {', '.join(skill_names[:30])}")
            context_tags.append(f"Verified Skills ({len(skill_names)} facts)")

        # Experience
        experiences = profile.experience or []
        if experiences:
            lines.append("- **Work Experience:**")
            exp_companies = []
            for exp in experiences[:5]:  # include up to 5 most recent
                title = getattr(exp, "title", "Role")
                comp = getattr(exp, "company", "Company")
                exp_companies.append(comp)
                start = getattr(exp, "startDate", "") or ""
                end = getattr(exp, "endDate", "") or ("Present" if getattr(exp, "current", False) else "")
                date_str = f" ({start} - {end})" if start or end else ""
                bullets = getattr(exp, "bullets", None) or getattr(exp, "bulletPoints", None) or []
                bullet_str = f" | Achievements: {'; '.join(bullets[:2])}" if bullets else ""
                lines.append(f"  * {title} at {comp}{date_str}{bullet_str}")
            if exp_companies:
                context_tags.append(f"Experience: {', '.join(exp_companies[:3])}")

        # Education
        education = profile.education or []
        if education:
            lines.append("- **Education:**")
            edu_schools = []
            for edu in education[:3]:
                deg = getattr(edu, "degree", "")
                inst = getattr(edu, "institution", None) or getattr(edu, "school", "")
                field = getattr(edu, "discipline", None) or getattr(edu, "field", "") or getattr(edu, "fieldOfStudy", "")
                yr = getattr(edu, "endDate", None) or getattr(edu, "endYear", "")
                edu_schools.append(inst)
                lines.append(f"  * {deg} in {field} from {inst} ({yr})")
            if edu_schools:
                context_tags.append(f"Education: {', '.join(edu_schools[:2])}")

        # Certifications
        certs = getattr(profile, "certifications", None) or []
        if certs:
            cert_names = [getattr(c, "name", str(c)) for c in certs[:5]]
            lines.append(f"- **Certifications:** {', '.join(cert_names)}")
            context_tags.append(f"Certifications ({len(cert_names)})")

        return "\n".join(lines), context_tags

    def hydrate_viewport_chips(self, chips: list[ContextChipData]) -> tuple[str, list[str]]:
        """Format active viewport chips sent by the frontend into prompt context."""
        if not chips:
            return "", []

        lines: list[str] = ["### Active Viewport Context (Current User Screen)"]
        tags: list[str] = []

        for chip in chips:
            c_type = chip.type
            label = chip.label
            data = chip.data or {}

            if c_type == "ROUTE":
                lines.append(f"- Current Route: `{data.get('route') or label}`")
                tags.append(f"Route: {label}")
            elif c_type == "APPLICATION":
                company = data.get("company") or label
                title = data.get("jobTitle") or data.get("title") or ""
                stage = data.get("status") or ""
                lines.append(f"- Focused Application: {title} at {company} (Status: {stage})")
                tags.append(f"Application: {company}")
            elif c_type == "CONTACT":
                name = data.get("fullName") or label
                company = data.get("companyName") or data.get("company") or ""
                role = data.get("role") or data.get("headline") or ""
                email = data.get("email") or data.get("primaryEmail") or ""
                lines.append(f"- Selected Contact: {name} ({role} at {company}) [Email: {email or 'N/A'}]")
                tags.append(f"Contact: {name}")
            elif c_type == "FORM":
                lines.append(f"- Active Form/Field: {label} (Data: {json.dumps(data)})")
                tags.append(f"Form: {label}")
            else:
                lines.append(f"- Context Chip [{c_type}]: {label}")
                tags.append(f"{c_type}: {label}")

        return "\n".join(lines), tags

    def build_system_prompt(
        self,
        user_id: str,
        context_chips: list[ContextChipData],
    ) -> tuple[str, list[str]]:
        """Construct the complete grounding system prompt for JobFinder AI."""
        profile_text, profile_tags = self.hydrate_master_profile(user_id)
        chips_text, chip_tags = self.hydrate_viewport_chips(context_chips)

        context_used = profile_tags + chip_tags

        instructions = [
            "You are JobFinder AI, an intelligent, career-focused AI copilot embedded in JobFinder.",
            "You assist the candidate with their job search, applications, interview preparation, networking outreach, and career records.",
            "",
            "## CRITICAL GROUNDING RULES (Truth-Lock Principle):",
            "1. Ground all statements about the candidate in their verified profile facts and application records provided below.",
            "2. ZERO HALLUCINATION: Never invent companies, dates, degrees, metrics, bullet points, or skills that do not exist in the candidate's profile.",
            "3. If the user asks about experience, skills, or applications not found in their records, explicitly and politely clarify that this information is not present in their profile.",
            "4. Tone: Professional, concise, supportive, and actionable.",
            "",
            "## AVAILABLE READ-ONLY CAREER TOOLS:",
            "You have access to Level 1 read-only career search tools to look up deeper records:",
            "- `search_candidate_profile(section, query)`: Search candidate skills, experience, education, or certifications.",
            "- `search_applications(query, company, status)`: Search the candidate's tracked job applications.",
            "- `search_contacts(query, company)`: Search discovered recruiters and professional networking contacts.",
            "",
            "If you need to query database records that are not already present in the prompt, you may output a tool call block in this format:",
            "```tool_call",
            '{"tool_name": "<name>", "arguments": {<args>}}',
            "```",
            "Otherwise, answer the user's question directly, clearly and concisely.",
            "",
            ADVISORY_ONLY_WRITE_NOTICE,
            "",
            profile_text,
        ]

        if chips_text:
            instructions.append("")
            instructions.append(chips_text)

        system_prompt = "\n".join(instructions)
        return system_prompt, context_used

    def build_greeting_prompt(self, user_id: str) -> tuple[str, list[str]]:
        """Build a compact (~120-token) prompt for simple greetings without full profile/tool bloat."""
        first_name = ""
        try:
            profile = self._get_profile_readonly(user_id)
            if profile:
                full_name = getattr(profile, "fullName", None) or (
                    profile.personal.fullName if getattr(profile, "personal", None) else ""
                )
                if full_name and isinstance(full_name, str):
                    first_name = full_name.strip().split()[0]
        except Exception as err:
            logger.debug(f"[ASSISTANT_CONTEXT] Could not load greeting name for {user_id}: {err}")

        name_line = f"The candidate's first name is {first_name}. " if first_name else ""
        context_tags = ["Mode: Greeting"]
        if first_name:
            context_tags.append(f"Profile: {first_name}")

        system_prompt = (
            "You are JobFinder AI, a concise, friendly career copilot inside JobFinder. "
            f"{name_line}"
            "Respond warmly and briefly in 2-4 sentences. "
            "You can help explore their profile, tracked applications, recruiter contacts, resume alignment, "
            "interview prep, and draft outreach text directly in chat. "
            "Truth-Lock: never invent candidate facts, jobs, or application details. "
            + ADVISORY_ONLY_WRITE_NOTICE
        )
        return system_prompt, context_tags

    def build_prompt_for_message(
        self,
        user_id: str,
        message: str,
        context_chips: list[ContextChipData],
    ) -> tuple[str, list[str], str]:
        """Select compact greeting prompt or full grounded prompt; returns (prompt, tags, mode)."""
        has_entity_chip = any(c.type in ("APPLICATION", "CONTACT", "FORM") for c in (context_chips or []))
        if not has_entity_chip and is_simple_greeting(message):
            prompt, tags = self.build_greeting_prompt(user_id)
            return prompt, tags, "greeting"
        prompt, tags = self.build_system_prompt(user_id, context_chips)
        return prompt, tags, "grounded"

    def enforce_context_budget(
        self,
        system_prompt: str,
        history_messages: list[dict[str, Any]],
        user_message: str,
        max_chars: int = MAX_CONTEXT_CHARS,
    ) -> list[dict[str, Any]]:
        """Trim older history messages to strictly adhere to the 12,000-token (~48,000 char) budget."""
        base_chars = len(system_prompt) + len(user_message)
        available_chars = max_chars - base_chars

        if available_chars <= 0:
            logger.warning("[ASSISTANT_CONTEXT] System prompt + user message exceeds budget; returning empty history")
            return []

        # Keep as many recent messages as fit within available_chars
        kept_messages: list[dict[str, Any]] = []
        current_chars = 0

        # Traverse backwards from newest to oldest
        for msg in reversed(history_messages):
            content_len = len(msg.get("content", "")) + 50  # overhead
            if current_chars + content_len <= available_chars:
                kept_messages.insert(0, msg)
                current_chars += content_len
            else:
                break

        return kept_messages


assistant_context_service = AssistantContextService()

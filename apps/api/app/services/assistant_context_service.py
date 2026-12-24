"""Context Hydration, Master Profile Grounding, and Viewport Token Budgeting Service.

Enforces:
1. Truth-Lock: Only candidate facts present in Master Profile or retrieved via tools are used.
2. Viewport context chip parsing & injection (ROUTE, APPLICATION, CONTACT, FORM).
3. 12,000 token context budget cap (~48,000 characters).
"""

import json
import logging
from typing import Any, Optional

from app.schemas.assistant import ContextChipData
from app.db.repositories.profile_repo import profile_repo

logger = logging.getLogger("jobFinder.ai.assistant_context_service")

MAX_CONTEXT_TOKENS = 12000
CHARS_PER_TOKEN = 4
MAX_CONTEXT_CHARS = MAX_CONTEXT_TOKENS * CHARS_PER_TOKEN  # ~48,000 chars


class AssistantContextService:
    """Manages context assembly, grounding facts, and token budgeting for JobFinder AI."""

    def hydrate_master_profile(self, user_id: str) -> tuple[str, list[str]]:
        """Hydrate candidate Master Profile facts into formatted markdown and context tags.

        Adheres strictly to Truth-Lock: returns only verified candidate evidence.
        """
        profile = profile_repo.get_by_user_id(user_id)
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
            profile_text,
        ]

        if chips_text:
            instructions.append("")
            instructions.append(chips_text)

        system_prompt = "\n".join(instructions)
        return system_prompt, context_used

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

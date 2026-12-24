"""Level 1 Read-Only Career Grounding Tool Registry.

Provides read-only access to:
1. Master Profile candidate facts & Truth-Lock evidence
2. Active job applications and pipeline statuses
3. Discovered recruiter and networking contacts

Guarantees:
- Read-only: zero Firestore mutations or database writes
- Strict user-tenant isolation: all queries require and enforce authenticated user_id
- Parameter validation: strongly-typed Pydantic validation
- Grounded truth: clearly distinguishes verified facts from unrecorded information
"""

import logging
from typing import Any, Literal, Optional
from pydantic import BaseModel, ConfigDict, Field

from app.db.repositories.application_repo import application_repo
from app.db.repositories.opportunity_contact_repo import opportunity_contact_repo
from app.db.repositories.profile_repo import profile_repo
from app.schemas.application import ApplicationStage

logger = logging.getLogger("jobFinder.ai.tools.career_read_tools")


# --- Tool Input Schemas ---

class SearchProfileParams(BaseModel):
    """Parameters for searching candidate Master Profile facts."""

    model_config = ConfigDict(extra="forbid")

    query: Optional[str] = Field(
        default=None,
        description="Optional skill, job title, company, technology, or topic to filter profile facts",
    )
    section: Optional[Literal["skills", "experience", "education", "certifications", "summary", "all"]] = Field(
        default="all",
        description="Profile section to search: 'skills', 'experience', 'education', 'certifications', 'summary', or 'all'",
    )


class SearchApplicationsParams(BaseModel):
    """Parameters for querying job application tracking records."""

    model_config = ConfigDict(extra="forbid")

    query: Optional[str] = Field(
        default=None,
        description="Search term to match against job title, company name, or application notes",
    )
    status: Optional[str] = Field(
        default=None,
        description="Filter by pipeline stage (e.g. 'SAVED', 'READY_TO_APPLY', 'APPLIED', 'INTERVIEWING', 'OFFERS', 'REJECTED')",
    )
    company: Optional[str] = Field(
        default=None,
        description="Filter applications by specific company name",
    )


class SearchContactsParams(BaseModel):
    """Parameters for querying professional and recruiter contacts."""

    model_config = ConfigDict(extra="forbid")

    query: Optional[str] = Field(
        default=None,
        description="Search term matching recruiter name, job title, email, or company name",
    )
    company: Optional[str] = Field(
        default=None,
        description="Filter contacts by company name (e.g. 'Stripe', 'Google')",
    )


# --- Tool Implementation Functions ---

def search_candidate_profile(user_id: str, params: SearchProfileParams) -> dict[str, Any]:
    """Retrieve verified candidate facts from Master Profile.
    
    Adheres to Truth-Lock: returns only facts confirmed in the user profile.
    """
    profile = profile_repo.get_by_user_id(user_id)
    if not profile:
        return {
            "found": False,
            "message": "Candidate Master Profile has not been created yet or is empty.",
            "data": {},
        }

    section = params.section or "all"
    q = (params.query or "").strip().lower()

    data: dict[str, Any] = {}

    # 1. Summary & Identity
    if section in ("all", "summary"):
        full_name = getattr(profile, "fullName", None) or (profile.personal.fullName if getattr(profile, "personal", None) else "")
        headline = getattr(profile, "headline", None) or ""
        loc = getattr(profile, "location", None) or (
            f"{profile.personal.city}, {profile.personal.country}"
            if getattr(profile, "personal", None) and profile.personal.city
            else ""
        )
        data["identity"] = {
            "fullName": full_name,
            "headline": headline,
            "location": loc,
            "summary": profile.summary,
            "yearsOfExperience": getattr(profile, "yearsOfExperience", None) or getattr(getattr(profile, "autofill", None), "yearsOfExperience", None),
            "targetRole": getattr(profile, "targetRole", None) or (
                profile.preferences.desiredRoles[0]
                if getattr(profile, "preferences", None) and profile.preferences.desiredRoles
                else None
            ),
        }

    # 2. Skills
    if section in ("all", "skills"):
        all_skills = profile.skills or []
        skill_names = [s.name if hasattr(s, "name") else str(s) for s in all_skills]
        if q:
            filtered_skills = [s for s in skill_names if q in s.lower()]
        else:
            filtered_skills = skill_names
        data["skills"] = filtered_skills

    # 3. Work Experience (Truth-Lock grounded)
    if section in ("all", "experience"):
        experiences = []
        raw_exp = profile.experience or []
        for exp in raw_exp:
            title = getattr(exp, "title", "")
            company = getattr(exp, "company", "")
            role_str = f"{title} at {company}".lower()
            desc_str = (getattr(exp, "description", "") or "").lower()
            bullets = getattr(exp, "bullets", None) or getattr(exp, "bulletPoints", None) or []
            bullets_str = " ".join(bullets).lower()

            if not q or (q in role_str or q in desc_str or q in bullets_str):
                is_curr = getattr(exp, "current", None) if hasattr(exp, "current") else getattr(exp, "isCurrent", False)
                experiences.append({
                    "title": title,
                    "company": company,
                    "startDate": getattr(exp, "startDate", ""),
                    "endDate": getattr(exp, "endDate", None) or ("Present" if is_curr else ""),
                    "isCurrent": bool(is_curr),
                    "description": getattr(exp, "description", ""),
                    "bullets": bullets,
                    "verified": getattr(exp, "verified", True),
                })
        data["experience"] = experiences

    # 4. Education
    if section in ("all", "education"):
        educations = []
        for edu in profile.education or []:
            degree = getattr(edu, "degree", "")
            field = getattr(edu, "discipline", None) or getattr(edu, "fieldOfStudy", "")
            institution = getattr(edu, "school", None) or getattr(edu, "institution", "")
            grad_year = getattr(edu, "endYear", None) or getattr(edu, "graduationYear", "")
            edu_str = f"{degree} in {field} from {institution}".lower()
            if not q or q in edu_str:
                educations.append({
                    "degree": degree,
                    "fieldOfStudy": field,
                    "institution": institution,
                    "graduationYear": grad_year,
                })
        data["education"] = educations

    # 5. Certifications & Verified Courses
    if section in ("all", "certifications"):
        certs = []
        for cert in getattr(profile, "certifications", []) or []:
            name = getattr(cert, "name", str(cert))
            if not q or q in name.lower():
                certs.append(cert.model_dump() if hasattr(cert, "model_dump") else str(cert))
        data["certifications"] = certs

    return {
        "found": True,
        "query": params.query,
        "section": section,
        "data": data,
    }


def search_applications(user_id: str, params: SearchApplicationsParams) -> dict[str, Any]:
    """Retrieve application tracking records for the authenticated user."""
    # Resolve stage filter if provided
    stage_filter: Optional[ApplicationStage] = None
    if params.status:
        try:
            norm_status = params.status.strip().lower()
            stage_filter = ApplicationStage(norm_status)
        except ValueError:
            pass

    records = application_repo.list_for_user(user_id=user_id, status=stage_filter)
    q = (params.query or "").strip().lower()
    comp = (params.company or "").strip().lower()

    matching_apps: list[dict[str, Any]] = []
    for rec in records:
        title_str = (getattr(rec, "jobTitle", "") or "").lower()
        company_val = getattr(rec, "company", None) or getattr(rec, "companyName", "")
        company_str = (company_val or "").lower()
        notes_str = (getattr(rec, "notes", "") or "").lower()

        # Company filter match
        if comp and comp not in company_str:
            continue

        # General query match
        if q and not (q in title_str or q in company_str or q in notes_str):
            continue

        matching_apps.append({
            "applicationId": rec.id,
            "companyName": company_val,
            "jobTitle": rec.jobTitle,
            "status": rec.status.value if hasattr(rec.status, "value") else str(rec.status),
            "appliedAt": rec.appliedAt,
            "createdAt": getattr(rec, "createdAt", ""),
            "updatedAt": getattr(rec, "updatedAt", ""),
            "salary": getattr(rec, "salarySnippet", None) or getattr(rec, "salary", ""),
            "location": getattr(rec, "location", ""),
            "notes": getattr(rec, "notes", ""),
        })

    return {
        "count": len(matching_apps),
        "query": params.query,
        "companyFilter": params.company,
        "statusFilter": params.status,
        "applications": matching_apps,
    }


def search_contacts(user_id: str, params: SearchContactsParams) -> dict[str, Any]:
    """Retrieve professional and recruiter contacts for the authenticated user."""
    q = (params.query or "").strip().lower()
    comp = (params.company or "").strip().lower()

    results: list[dict[str, Any]] = []

    # If company specified, query by company
    if comp:
        contacts = opportunity_contact_repo.list_active_contacts_for_company(
            user_id=user_id,
            company_name_or_key=comp,
        )
    else:
        # Otherwise gather active contacts from in-memory cache / opportunity lookups
        contacts_dict: dict[str, Any] = {}
        for key, contact in opportunity_contact_repo._memory_cache.items():
            if contact.userId == user_id and not contact.isDeleted:
                contacts_dict[contact.id] = contact
        contacts = list(contacts_dict.values())

    for c in contacts:
        name_str = (getattr(c, "fullName", "") or "").lower()
        role_val = getattr(c, "roleTitle", None) or getattr(c, "headline", None) or getattr(c, "role", "")
        role_str = (role_val or "").lower()
        comp_val = getattr(c, "companyName", "")
        company_str = (comp_val or "").lower()
        email_val = getattr(c, "email", None) or getattr(c, "primaryEmail", "")
        email_str = (email_val or "").lower()

        if q and not (q in name_str or q in role_str or q in company_str or q in email_str):
            continue

        results.append({
            "contactId": c.id,
            "fullName": c.fullName,
            "role": role_val,
            "companyName": comp_val,
            "primaryEmail": email_val,
            "linkedinUrl": getattr(c, "linkedinUrl", None),
            "roleStatus": getattr(c, "roleEvidenceStatus", None) or getattr(c, "roleStatus", ""),
            "isOutreachSent": getattr(c, "isOutreachSent", False),
        })

    return {
        "count": len(results),
        "query": params.query,
        "company": params.company,
        "contacts": results,
    }


# Tool Dispatch Map
CAREER_READ_TOOLS: dict[str, Any] = {
    "search_candidate_profile": {
        "name": "search_candidate_profile",
        "description": "Search candidate Master Profile for verified skills, experience, education, and achievements.",
        "params_cls": SearchProfileParams,
        "handler": search_candidate_profile,
    },
    "search_applications": {
        "name": "search_applications",
        "description": "Search active job applications pipeline by company, status, or job title.",
        "params_cls": SearchApplicationsParams,
        "handler": search_applications,
    },
    "search_contacts": {
        "name": "search_contacts",
        "description": "Search discovered networking and recruiter contacts by company or recruiter name.",
        "params_cls": SearchContactsParams,
        "handler": search_contacts,
    },
}


def execute_career_read_tool(user_id: str, tool_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    """Execute a Level 1 read-only career tool with validated arguments."""
    tool = CAREER_READ_TOOLS.get(tool_name)
    if not tool:
        return {
            "error": f"Unknown tool: '{tool_name}'. Available tools: {list(CAREER_READ_TOOLS.keys())}",
            "found": False,
        }
    params_cls = tool["params_cls"]
    handler = tool["handler"]
    try:
        validated_params = params_cls(**(arguments or {}))
    except Exception as e:
        return {
            "error": f"Invalid arguments for tool '{tool_name}': {e}",
            "found": False,
        }
    return handler(user_id, validated_params)

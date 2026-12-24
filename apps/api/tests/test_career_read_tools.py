"""Unit tests for Level 1 Read-Only Career Grounding Tools."""

import pytest
from app.ai.tools.career_read_tools import (
    search_candidate_profile,
    search_applications,
    search_contacts,
    SearchProfileParams,
    SearchApplicationsParams,
    SearchContactsParams,
)
from app.schemas.profile import Profile, ExperienceFact, EducationFact, SkillFact, PersonalContact
from app.schemas.application import ApplicationRecordDTO, ApplicationStage
from app.schemas.opportunity_contact import DiscoveredContact
from app.db.repositories.profile_repo import profile_repo
from app.db.repositories.application_repo import application_repo
from app.db.repositories.opportunity_contact_repo import opportunity_contact_repo


@pytest.fixture
def test_user_data(monkeypatch):
    """Seed test profile, application, and contact data for user_456."""
    monkeypatch.setattr("app.db.repositories.profile_repo.get_firestore_client", lambda: None)
    monkeypatch.setattr("app.db.repositories.application_repo.get_firestore_client", lambda: None)
    monkeypatch.setattr("app.db.repositories.opportunity_contact_repo.get_firestore_client", lambda: None)

    user_id = "user_read_tools_test"

    # Seed Profile
    personal = PersonalContact(
        fullName="Alex Rivera",
        email="alex@rivera.dev",
        phone="+15551234567",
        city="San Francisco",
        country="USA",
    )
    profile = Profile(
        userId=user_id,
        personal=personal,
        summary="Experienced engineer specializing in distributed systems and high-throughput APIs.",
        skills=[
            SkillFact(id="sk_1", name="Go", category="programming", proficiency="advanced", verified=True, source="candidate_confirmed"),
            SkillFact(id="sk_2", name="Python", category="programming", proficiency="advanced", verified=True, source="candidate_confirmed"),
            SkillFact(id="sk_3", name="Kubernetes", category="tools", proficiency="advanced", verified=True, source="candidate_confirmed"),
            SkillFact(id="sk_4", name="PostgreSQL", category="data", proficiency="advanced", verified=True, source="candidate_confirmed"),
            SkillFact(id="sk_5", name="Kafka", category="data", proficiency="advanced", verified=True, source="candidate_confirmed"),
        ],
        experience=[
            ExperienceFact(
                id="exp_1",
                title="Lead Backend Engineer",
                company="Stripe",
                startDate="2023-01",
                endDate=None,
                current=True,
                description="Architected real-time payment ingestion pipelines.",
                bullets=["Scaled throughput 3x", "Reduced P99 latency by 45ms"],
                verified=True,
                source="candidate_confirmed",
                category="engineering",
            ),
            ExperienceFact(
                id="exp_2",
                title="Software Engineer",
                company="Datadog",
                startDate="2021-03",
                endDate="2022-12",
                current=False,
                description="Built telemetry collectors.",
                bullets=["Automated agent deployments"],
                verified=True,
                source="candidate_confirmed",
                category="engineering",
            ),
        ],
        education=[
            EducationFact(
                id="edu_1",
                degree="B.S. in Computer Science",
                field="Computer Science",
                institution="UC Berkeley",
                endDate="2020",
                verified=True,
            )
        ],
    )
    profile_repo.save(profile)

    # Seed Applications
    app1 = ApplicationRecordDTO(
        id="app_test_01",
        userId=user_id,
        company="Stripe",
        jobTitle="Staff Infrastructure Engineer",
        status=ApplicationStage.INTERVIEWING,
        appliedAt="2026-11-01T10:00:00Z",
        notes="Technical screen scheduled for Thursday.",
    )
    app2 = ApplicationRecordDTO(
        id="app_test_02",
        userId=user_id,
        company="Linear",
        jobTitle="Senior Backend Engineer",
        status=ApplicationStage.SAVED,
        appliedAt=None,
        notes="Drafting tailored resume.",
    )
    application_repo._memory_cache[app1.id] = app1
    application_repo._memory_cache[app2.id] = app2

    # Seed Contact
    contact1 = DiscoveredContact(
        id="cnt_test_01",
        userId=user_id,
        opportunityId="opp_stripe_01",
        fullName="Sarah Jenkins",
        roleTitle="Technical Recruiter",
        companyName="Stripe",
        email="sarah.jenkins@stripe.com",
        linkedinUrl="https://linkedin.com/in/sarahjenkins-recruiter",
        roleEvidenceStatus="CURRENT_CONFIRMED",
    )
    opportunity_contact_repo.save_contact(contact1)

    return user_id


def test_search_candidate_profile_skills_and_experience(test_user_data):
    """search_candidate_profile returns verified profile facts for authenticated user."""
    user_id = test_user_data

    # Search skills
    skills_res = search_candidate_profile(user_id, SearchProfileParams(section="skills", query="kube"))
    assert skills_res["found"] is True
    assert "Kubernetes" in skills_res["data"]["skills"]
    assert "Go" not in skills_res["data"]["skills"]

    # Search experience
    exp_res = search_candidate_profile(user_id, SearchProfileParams(section="experience", query="stripe"))
    assert exp_res["found"] is True
    assert len(exp_res["data"]["experience"]) == 1
    assert exp_res["data"]["experience"][0]["company"] == "Stripe"
    assert exp_res["data"]["experience"][0]["title"] == "Lead Backend Engineer"


def test_search_candidate_profile_empty_for_unknown_user():
    """Unseeded user returns clean ungrounded notice without errors."""
    res = search_candidate_profile("user_non_existent", SearchProfileParams())
    assert res["found"] is False


def test_search_applications_by_company_and_stage(test_user_data):
    """search_applications filters correctly by company and status."""
    user_id = test_user_data

    # Filter by company
    res_company = search_applications(user_id, SearchApplicationsParams(company="Stripe"))
    assert res_company["count"] == 1
    assert res_company["applications"][0]["companyName"] == "Stripe"
    assert res_company["applications"][0]["status"] == "interviewing"

    # Filter by stage
    res_saved = search_applications(user_id, SearchApplicationsParams(status="SAVED"))
    assert res_saved["count"] == 1
    assert res_saved["applications"][0]["companyName"] == "Linear"


def test_search_contacts_by_company_and_name(test_user_data):
    """search_contacts retrieves active contacts strictly partitioned by tenant."""
    user_id = test_user_data

    res = search_contacts(user_id, SearchContactsParams(company="Stripe"))
    assert res["count"] == 1
    assert res["contacts"][0]["fullName"] == "Sarah Jenkins"
    assert res["contacts"][0]["primaryEmail"] == "sarah.jenkins@stripe.com"

    # Isolation check: other user cannot see this contact
    other_res = search_contacts("other_user_999", SearchContactsParams(company="Stripe"))
    assert other_res["count"] == 0

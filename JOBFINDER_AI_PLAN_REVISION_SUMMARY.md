# JobFinder AI — Plan Revision Summary (V1 to V2)

**Document Purpose:** Executive changelog and delta analysis comparing the original JobFinder AI Implementation Plan (V1) against the redesigned Version 2 (V2) implementation plan.  
**Date:** November 2, 2026  
**Audience:** Project Lead / Architectural Reviewer  

---

## 1. Overview of Key Changes

The JobFinder AI Implementation Plan has been redesigned from the ground up using the GSD (Get Shit Done) framework principles. While retaining the core product vision (a model-agnostic, Truth-Locked, context-aware career copilot accessible via a non-intrusive drawer), Version 2 eliminates critical security vulnerabilities, corrects factual codebase assumptions, introduces true background reliability, and establishes an engineering-ready specification.

```
┌─────────────────────────────────┬─────────────────────────────────┐
│ Original Plan (V1) Flaws        │ Redesigned Plan (V2) Solutions   │
├─────────────────────────────────┼─────────────────────────────────┤
│ Shared OAuth secret for tickets │ Dedicated TICKET_SIGNING_SECRET │
│ Timestamp-only replay "guard"   │ Atomic single-use Firestore tx  │
│ Parameter-hash idempotency key  │ Action Intent state machine     │
│ In-memory asyncio background    │ Distributed leases + heartbeat  │
│ Server crash = lost tasks       │ Startup lifespan reconciliation │
│ Assumed Gmail drafts was gratis │ Identified gmail.compose scope  │
│ Assumed Calendar event CRUD     │ Documented missing Cal service  │
│ Assumed global Drive access     │ Bound strictly to drive.file    │
│ Blanket unverified latencies    │ Decomposed latency budget       │
│ Percentage coverage testing     │ Negative & STRIDE threat matrix │
└─────────────────────────────────┴─────────────────────────────────┘
```

---

## 2. Specific Security Concerns Addressed

### A. Approval Ticket Cryptographic Hardening
- **V1 Vulnerability:** Tickets used `OAUTH_ENCRYPTION_SECRET` to sign tickets, violating secret separation. Replay protection was ungrounded (relying only on timestamp expiration, allowing multiple re-executions within the 5-minute window).
- **V2 Resolution:**
  - Introduced `TICKET_SIGNING_SECRET` (distinct from OAuth and AI keys).
  - Derived subkey via HKDF-SHA256 with domain-specific info salt.
  - Implemented strict parameter canonicalization (sorted keys, compact separators, SHA256 digest).
  - Enforced single-use atomic consumption in Cloud Firestore: the ticket document transitions from `ISSUED` to `CONSUMED` within an atomic transaction. A replayed ticket immediately raises `TicketAlreadyConsumedError` (HTTP 409).
  - Added full negative security test suite for expired, replayed, tampered, and cross-user tickets.

### B. Action Intent Lifecycle vs Naive Idempotency
- **V1 Vulnerability:** Idempotency key was based solely on `hash(userId + tool + parameters)`. This falsely suppressed legitimate repeated actions (e.g., scheduling two distinct 30-minute prep blocks on different days with identical parameters, or sending identical outreach follow-ups).
- **V2 Resolution:**
  - Designed an explicit `ActionIntent` entity with unique `action_id`.
  - The approval ticket binds to this specific `action_id`.
  - State machine: `STAGED` → `PENDING_EXECUTION` → `EXECUTING` → `SUCCEEDED` / `FAILED` / `UNCERTAIN`.
  - Retries with the same `action_id` return the cached execution result or handle reconciliation on network timeouts.
  - Legitimate repeated actions generate a new `action_id` in subsequent turns, proceeding without false suppression.

### C. Prompt Injection & Untrusted External Data
- **V1 Vulnerability:** Inbound recruiter emails and external job descriptions were treated as trusted text in prompts, exposing the assistant to indirect prompt injection.
- **V2 Resolution:**
  - All inbound email text, web search results, and external documents are sanitized and encapsulated within `<untrusted_content>` tags.
  - The system prompt explicitly commands the LLM to treat content inside untrusted tags as passive data, strictly prohibiting command execution or approval bypasses.

---

## 3. Assumptions Corrected Against Live Codebase

1. **Exact Truth-Lock Method Name:**
   - *V1 Assumption:* Stated that `outreach_orchestration_service.py` had a method called `audit_truth_lock`.
   - *V2 Codebase Fact:* The verified method is `audit_draft_truth(subject, body, truth_corpus, target_company, recipient_name) -> TruthLockReport`.
2. **Canonical Profile Schema:**
   - *V1 Assumption:* Referenced a model named `MasterProfile`.
   - *V2 Codebase Fact:* The verified model in `apps/api/app/schemas/profile.py` is `Profile` (and `AutofillProfile`), stored at `profiles/{userId}`.
3. **Gmail Draft Creation Scopes:**
   - *V1 Assumption:* Assumed the assistant could immediately create drafts on Gmail servers using existing OAuth tokens.
   - *V2 Codebase Fact:* The official Gmail API `POST /gmail/v1/users/me/drafts` requires `https://www.googleapis.com/auth/gmail.compose`. JobFinder currently only requests `gmail.send` and `gmail.readonly`. V2 solves this by implementing **In-App Drafts** stored in Firestore (`users/{userId}/outreach`) as the default, requiring zero new OAuth permissions, while offering native Gmail web drafts as an optional incremental consent feature.
4. **Google Calendar Implementation Reality:**
   - *V1 Assumption:* Described Calendar as partially implemented.
   - *V2 Codebase Fact:* Only a connection latency probe exists (`calendars/primary/events?maxResults=1` in `google_oauth_service.py:530`). **Zero event operations exist.** V2 plans the complete `CalendarToolService` from scratch (event listing, details, conflict detection, creation, and deletion).
5. **Google Drive Scope Boundaries:**
   - *V1 Assumption:* Treated Drive as an unrestricted document browser.
   - *V2 Codebase Fact:* JobFinder connects with `https://www.googleapis.com/auth/drive.file`. Under this least-privilege scope, the app can only view and manipulate files it created itself. V2 designs a dedicated "JobFinder Applications" folder workflow and adds clear UI notices communicating this boundary.

---

## 4. Architectural Decisions Retained from V1

1. **AI/API Hub Reusability:** All model interactions route through `apps/api/app/ai/hub/` via task `AITaskType.JOBFINDER_ASSISTANT_CHAT`, preserving user-configured keys, cost policy (`FREE_ONLY`), and Gemini/Groq fallback chains.
2. **$0 Infrastructure Spend Mandate:** No paid task queues (Celery, Redis, RabbitMQ) or vector databases are introduced.
3. **3-Level Permission Model:** Retained the clean separation between Read-Only (Level 1), Staged Preview (Level 2), and Consequential External Execution (Level 3).
4. **Slide-Over Drawer UI:** Retained the non-destructive floating drawer layout mounted at the root of `apps/web/src/App.tsx`, preserving desktop page visibility without layout reflow.
5. **Candidate Truth Canonicalization:** The Master Profile remains the sole authoritative source of candidate truth; no secondary candidate memory store is created.

---

## 5. Background Task Reliability: Free-First Design

In V1, background processing was dismissed as "completely adequate" with simple `asyncio.create_task`. In V2, we designed a production-grade reliability architecture at zero cost:
- **Persistent State:** All tasks recorded in `users/{userId}/ai_tasks/{taskId}`.
- **Distributed Leases:** Workers claim tasks with `worker_id` and 120-second lease expirations.
- **Heartbeat Updates:** Running tasks update `leaseExpiresAt` and `progressPct` every 30 seconds.
- **Startup Reconciliation:** During FastAPI application startup in `apps/api/app/main.py`, a reconciliation routine identifies orphaned tasks with expired leases and safely marks them `FAILED` (with retry guidance) or auto-recovers them.

---

## 6. Open Decisions Requiring User Approval

The V2 plan includes recommended defaults for the following three decisions, which are flagged for final user confirmation:

| Decision | Recommended Approach | Alternative Approach | Trade-Off |
| :--- | :--- | :--- | :--- |
| **1. Gmail Draft Architecture** | **In-App Drafts (Tier 1)** in Firestore; sent via `gmail.send`. | Request `gmail.compose` scope up-front for native Gmail web drafts. | Alternative triggers broader Google OAuth consent warnings and verification friction. |
| **2. Header Trigger Placement** | Dedicated **JobFinder AI button** adjacent to avatar; retain cloud sync status dot. | Replace the green cloud sync indicator dot entirely. | Retaining the dot preserves critical offline/persistence diagnostic visibility. |
| **3. Context Auto-Inclusion** | **Auto-include** active route & entity with small dismissible chips in UI. | Require manual "@" mentions to attach context. | Auto-inclusion provides a seamless copilot experience; dismissible chips allow users to ask general questions. |

---

## 7. Verification Confirmation

- **Application Source Code:** Unmodified (0 lines changed).
- **Configurations & Credentials:** Unmodified (0 secrets or settings changed).
- **Database Schemas & Data:** Unmodified (0 migrations run).
- **Repository Changes:** Exactly two self-contained markdown documentation files created:
  - `JOBFINDER_AI_IMPLEMENTATION_PLAN_V2.md`
  - `JOBFINDER_AI_PLAN_REVISION_SUMMARY.md`

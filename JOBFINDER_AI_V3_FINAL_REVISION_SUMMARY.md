# JobFinder AI — V3 Final Revision Summary

**Document Purpose:** Architectural changelog and technical delta report for the final Version 3 (V3) JobFinder AI Implementation Plan.  
**Date:** November 2, 2026  
**Audience:** Project Lead / Lead Software Architect  

---

## 1. Executive Summary

This is the final planning revision for JobFinder AI. The architecture established in Version 2 has been preserved and rigorously refined. No features were implemented, no source code was altered, and no database or configuration changes were made.

Version 3 resolves the remaining edge cases and recovery ambiguities in the design, transforming the plan into a fully hardened, engineering-ready specification.

---

## 2. Preserved V2 Architectural Decisions

In strict accordance with project instructions, all proven architectural choices from Version 2 were preserved:
1. **AI/API Hub Exclusive Gateway:** Reuses `apps/api/app/ai/hub/` for model routing, user key vaulting, and cost-policy enforcement (`FREE_ONLY`).
2. **Three-Level Permission Taxonomy:** Level 1 (Read-only, automatic), Level 2 (Prepare/Stage preview), and Level 3 (External mutation, explicit user approval required).
3. **Dedicated Ticket Signing Secret:** Preserved `TICKET_SIGNING_SECRET`, isolated from OAuth and AI provider encryption keys.
4. **Action Intent Lifecycle:** Preserved unique `action_id` binding to prevent false suppression of legitimate repeated user requests.
5. **Free-First Storage & Reliability:** Preserved Cloud Firestore as the single persistence layer for conversations, actions, approval tickets, and task state without introducing Redis, Celery, or RabbitMQ.
6. **OAuth Scope Boundaries:** Preserved least-privilege principles, in-app drafts as the default, and the `drive.file` scope boundary.
7. **Candidate Truth Canonicalization:** Preserved `Profile` (`profiles/{userId}`) and `audit_draft_truth` as the sole canonical source of candidate facts.
8. **Slide-Over Drawer UI:** Preserved the non-intrusive right-side drawer layout, dedicated header trigger button, and retention of the existing cloud sync status dot.

---

## 3. Key Technical Refinements in Version 3

### A. Background Task Recovery & Safe Retry Semantics
- **8 Explicit Scenarios Defined:** Specified concrete state transitions and recovery behavior for:
  1. Queued but never claimed (safe to auto-claim in FIFO order).
  2. Running during server restart (read-only auto-resets to `QUEUED`; writes transition to `UNCERTAIN_NEEDS_RECONCILIATION`).
  3. Worker lease expires (lock revoked; reconciliation required if external call initiated).
  4. Failed before external API call (`externalCallInitiated == False`; safe to retry with exponential backoff).
  5. External API 200 OK but crash before DB update (**never retried blindly**; reconciliation mandatory).
  6. External API timeout / 504 (**never retried blindly**; reconciliation mandatory).
  7. Safe automatic retries (strictly restricted to read-only queries and un-executed tasks).
  8. Mandatory reconciliation (triggered for any unconfirmed external mutation).
- **Core Rule:** Never automatically re-execute an external side effect merely because its Firestore task record does not show success.

### B. External Action Failure and Reconciliation Protocols
- **Gmail:** Uses custom MIME headers (`X-JobFinder-Action-ID`, `X-JobFinder-Correlation-ID`) and queries sent items metadata to confirm delivery before allowing retries.
- **Google Calendar:** Injects `extendedProperties.private.jobFinderActionId = action_id` and unique `iCalUID = f"{action_id}@jobfinder.ai"` into `POST /events`. Queries primary calendar by extended property to detect whether the event was created.
- **Google Drive:** Tags uploaded multipart files with `appProperties: { "jobFinderActionId": action_id }`. Queries the JobFinder application folder by app property before re-attempting uploads.

### C. Approval Ticket and Execution Boundary Recovery
- **The Crash Window Solved:** Addressed the window where a ticket is consumed atomically in Firestore (`ticket.status = "CONSUMED"`, `action.status = "EXECUTING"`), but the process crashes before the external API call completes.
- **Resolution:**
  - The consumed ticket **never** becomes reusable.
  - The persistent `ActionIntent` document tracks `externalCallInitiated`.
  - On restart, if `externalCallInitiated == False` and the lease has expired, the action enters `STAGED_RECOVERY`. The UI displays a "Resume Execution" card allowing the user to resume the authorized action without needing to generate a new ticket.
  - If `externalCallInitiated == True`, the reconciliation protocol is triggered.

### D. Google Calendar Complete CRUD Specification
- **Expanded Beyond Create/Delete:** Added full specifications for `PATCH /calendars/primary/events/{eventId}` (`update_calendar_event`), including field-by-field diff previews, attendee updates, and mandatory conflict re-checking if start or end times are modified.
- **Timezone Safety:** Enforced canonical IANA timezone strings (`time_zone`) and strict validation of ISO 8601 strings with offsets.

### E. Google Drive Scope & File Access Realities
- **Aligned with Official Google Contracts:** Clarified that `drive.file` grants read/write/delete access **only** to files created by JobFinder or explicitly selected by the user.
- **Planned Capabilities:** Managed application directory (`"JobFinder Applications"`), tailored resume PDF uploads, cover letter uploads, and file listing. Accessing external user Drive files requires the Google Picker API with user selection, documented as a future enhancement.

### F. AI Tool Execution Controls & Guardrails
- **Operational Boundaries:**
  - Maximum 5 tool calls per turn.
  - Maximum 3 recursion / execution hops per turn.
  - Per-tool timeouts: 5.0s for internal repositories; 15.0s for Google Workspace APIs.
  - Overall turn timeout: 45.0s hard ceiling.
  - Tool retries: Max 1 retry for transient 5xx; 0 for 4xx errors.
  - Schema repair loop: Max 1 Pydantic self-correction turn.
  - Cyclic loop detection: Prohibits duplicate tool + parameter execution within the same turn.
  - Client cancellation: Cleanly releases locks when user aborts or closes the drawer.

### G. Performance & Benchmarking Precision
- Clearly distinguished between:
  - *Proposed Engineering Targets:* Internal context assembly `< 150ms`, tool registry `< 30ms`, total Level 1 turn `1.8 – 3.5s`.
  - *Measured Baseline Estimates:* LLM generation `1.5 – 3.0s` (Gemini 2.5 Flash), Google API latency `400 – 1200ms`.
  - *Verified Results:* Benchmarking protocol defined for pre-release synthetic testing.

---

## 4. GSD Planning Steps Performed

The installed GSD Core v1.19.0 framework was actively used to conduct this final review:
1. **Repository Drift Verification:** Inspected the live workspace to verify zero codebase drift since the checkpoint commit `f308b01`.
2. **Codebase Pattern Analysis:** Validated domain models against live schemas (`Profile` in `apps/api/app/schemas/profile.py`, `audit_draft_truth` in `outreach_orchestration_service.py`).
3. **Failure-Mode Mapping:** Enumerated the 8 background task recovery scenarios and external API reconciliation protocols using GSD error-recovery guidelines.
4. **Boundary & Gate Modeling:** Structured the 6 implementation phases with explicit dependency gates, ensuring Level 3 approval security (Phase 2) is established before external write tools are enabled (Phases 3–5).

---

## 5. Open Decisions Requiring User Approval

The following three architectural decisions have recommended defaults established in V3, awaiting your final sign-off before development begins:

1. **Gmail Draft Architecture:**
   - *Recommendation:* **Tier 1 (In-App Drafts)** stored in Firestore and sent via existing `gmail.send`. Zero new OAuth consent warnings required.
   - *Alternative:* Request `gmail.compose` up-front for native Gmail web drafts.
2. **Top Header Button Placement:**
   - *Recommendation:* Place the dedicated `JobFinder AI` trigger button (`[✨ JobFinder AI ⌘J]`) adjacent to the user avatar in `TopHeader.tsx`, retaining the existing green/rose cloud synchronization status indicator for diagnostic visibility.
   - *Alternative:* Replace the cloud sync dot entirely.
3. **Active View Context Auto-Inclusion:**
   - *Recommendation:* Automatically attach active route, company, and opportunity IDs to chat turns, displaying small dismissible chips in the drawer (`[Scale AI ×]`).
   - *Alternative:* Require manual `@` mentions.

---

## 6. Final Verification Confirmation

- **Application Source Code:** Unmodified (0 lines changed).
- **Configurations & Credentials:** Unmodified (0 secrets or settings changed).
- **Database Schemas & Data:** Unmodified (0 migrations run).
- **OAuth Scopes:** Unmodified (no scopes added or altered).
- **Dependencies:** Unmodified (no packages installed).
- **Implementation:** Zero implementation started.
- **Repository Changes:** Exactly two self-contained Markdown files created:
  - `JOBFINDER_AI_IMPLEMENTATION_PLAN_V3.md` (1,012 lines)
  - `JOBFINDER_AI_V3_FINAL_REVISION_SUMMARY.md` (145 lines)

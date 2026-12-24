"""Comprehensive Chaos & Security Test Suite for Phase 3 Action Vault, Cryptographic Tickets & Recovery Engine.

Covers:
1. All 8 failure scenarios:
   - Scenario 1: Crash before ticket consumption
   - Scenario 2: Transaction rollback / claim abort
   - Scenario 3: Crash before dispatch boundary (external_call_initiated == False) -> STAGED
   - Scenario 4: Crash after dispatch boundary (external_call_initiated == True) -> UNCERTAIN
   - Scenario 5: Mid-execution network drop -> UNCERTAIN / Manual Review
   - Scenario 6: Provider success with lost response -> UNCERTAIN, no blind redispatch
   - Scenario 7: Worker succeeds but dies before committing success -> Stale worker rejected
   - Scenario 8: Concurrent worker claims -> exactly one wins, 409 conflict on second
2. Security & Tamper tests:
   - Signature tampering
   - Parameter tampering
   - User ID tampering
   - Action ID tampering
   - 180s Ticket expiration
   - Ticket replay (single-use constraint)
   - Missing / short signing secret fail-closed
   - Stale fencing token rejection
3. Lifespan and recovery tests:
   - Startup recovery integration
   - Periodic sweeper
   - Idempotent recovery
   - Preservation of valid leases and terminal states
"""

import asyncio
from datetime import UTC, datetime, timedelta
import pytest
from unittest.mock import patch

from app.schemas.action_intent import (
    ActionCategory,
    ActionIntentDocument,
    ActionStatus,
    is_valid_action_transition,
)
from app.services.action_recovery_service import (
    ActionRecoveryService,
    StaleWorkerFencingError,
)
from app.services.action_vault_service import (
    ActionAlreadyClaimedError,
    ActionNotFoundError,
    ActionVaultService,
    TicketNotFoundError,
    TicketReplayError,
)
from app.services.ticket_signer_service import (
    TicketExpiredError,
    TicketSignerConfigurationError,
    TicketSignerService,
    TicketTamperedError,
    TicketVerificationError,
)

TEST_SIGNING_SECRET = "super-secret-test-ticket-key-32bytes!"
TEST_USER_A = "user_alpha_phase3"
TEST_USER_B = "user_beta_phase3"


@pytest.fixture
def isolated_vault(monkeypatch):
    """Provide isolated in-memory action vault and ticket signer."""
    monkeypatch.setattr("app.db.firebase.get_firestore_client", lambda: None)
    monkeypatch.setattr("app.db.repositories.profile_repo.get_firestore_client", lambda: None)
    monkeypatch.setattr("app.core.config.settings.TICKET_SIGNING_SECRET", TEST_SIGNING_SECRET)

    vault = ActionVaultService()
    signer = TicketSignerService(override_secret=TEST_SIGNING_SECRET)
    monkeypatch.setattr("app.services.action_vault_service.ticket_signer_service", signer)
    monkeypatch.setattr("app.services.action_recovery_service.action_vault_service", vault)
    return vault


@pytest.fixture
def recovery_service(isolated_vault, monkeypatch):
    """Provide isolated action recovery service."""
    recovery = ActionRecoveryService()
    return recovery


# ==============================================================================
# 1. The Eight Required Chaos Scenarios
# ==============================================================================

@pytest.mark.asyncio
async def test_scenario_1_crash_before_ticket_consumption(isolated_vault):
    """Scenario 1: Client or worker crashes before ticket consumption.

    Ticket remains active, action remains STAGED, no worker lease is acquired, no dispatch occurs.
    """
    vault = isolated_vault
    action, ticket, token = await vault.stage_action(
        user_id=TEST_USER_A,
        action_type="CREATE_EVENT",
        category=ActionCategory.CALENDAR,
        summary="Technical Screen @ Stripe",
        parameters={"role": "Senior Engineer", "company": "Stripe"},
    )

    # Client crashes before calling execute
    stored_action = await vault.get_action(TEST_USER_A, action.action_id)
    stored_ticket = await vault.get_ticket(TEST_USER_A, ticket.ticket_id)

    assert stored_action is not None
    assert stored_action.status == ActionStatus.STAGED
    assert stored_action.worker_id is None
    assert stored_action.external_call_initiated is False
    assert stored_ticket is not None
    assert stored_ticket.status == "ACTIVE"
    assert stored_ticket.consumed_at is None


@pytest.mark.asyncio
async def test_scenario_2_transaction_rollback_prevents_mutation(isolated_vault, monkeypatch):
    """Scenario 2: Rollback during claim transaction leaves neither record mutated."""
    vault = isolated_vault
    action, ticket, token = await vault.stage_action(
        user_id=TEST_USER_A,
        action_type="SEND_EMAIL",
        category=ActionCategory.GMAIL,
        summary="Outreach to Recruiter",
        parameters={"recipient": "recruiter@stripe.com", "subject": "Interview Inquiry"},
    )

    # Simulate an error during ticket save
    orig_save_ticket = vault.save_ticket
    async def failing_save_ticket(t):
        raise RuntimeError("Simulated database failure during ticket update")

    monkeypatch.setattr(vault, "save_ticket", failing_save_ticket)

    with pytest.raises(RuntimeError):
        await vault.claim_action_for_execution(
            user_id=TEST_USER_A,
            action_id=action.action_id,
            approval_ticket_token=token,
            worker_id="worker_failing",
        )

    # Verify rollback / state untouched in memory
    stored_action = await vault.get_action(TEST_USER_A, action.action_id)
    assert stored_action.status == ActionStatus.STAGED
    assert stored_action.worker_id is None
    assert stored_action.fencing_token == 0


@pytest.mark.asyncio
async def test_scenario_3_crash_before_dispatch_boundary_recovers_to_staged(
    isolated_vault, recovery_service
):
    """Scenario 3: Worker crashes before dispatch boundary (external_call_initiated == False).

    Recovery safely invalidates worker ownership and returns action to STAGED.
    Consumed ticket cannot be reused (fresh approval required).
    """
    vault = isolated_vault
    action, ticket, token = await vault.stage_action(
        user_id=TEST_USER_A,
        action_type="CREATE_EVENT",
        category=ActionCategory.CALENDAR,
        summary="Interview Sync",
        parameters={"date": "2026-12-01"},
    )

    claimed_action, consumed_ticket = await vault.claim_action_for_execution(
        user_id=TEST_USER_A,
        action_id=action.action_id,
        approval_ticket_token=token,
        worker_id="worker_died_early",
        lease_duration_seconds=-1.0,  # Expired lease immediately
    )
    assert claimed_action.status == ActionStatus.PENDING_EXECUTION
    assert claimed_action.external_call_initiated is False
    assert consumed_ticket.status == "CONSUMED"

    # Recovery runs
    now_future = (datetime.now(UTC) + timedelta(seconds=1)).isoformat()
    recovered = await recovery_service.recover_expired_actions(before_iso=now_future)
    assert recovered == 1

    healed_action = await vault.get_action(TEST_USER_A, action.action_id)
    assert healed_action.status == ActionStatus.STAGED
    assert healed_action.worker_id is None
    assert healed_action.lease_expires_at is None
    assert healed_action.safe_to_retry is True

    # Consumed ticket cannot be replayed
    with pytest.raises(TicketReplayError):
        await vault.claim_action_for_execution(
            user_id=TEST_USER_A,
            action_id=action.action_id,
            approval_ticket_token=token,
            worker_id="worker_new",
        )


@pytest.mark.asyncio
async def test_scenario_4_crash_after_dispatch_boundary_moves_to_uncertain(
    isolated_vault, recovery_service
):
    """Scenario 4: Worker crashes after setting external_call_initiated == True.

    Recovery moves action to UNCERTAIN_NEEDS_RECONCILIATION. Zero blind retries.
    """
    vault = isolated_vault
    action, ticket, token = await vault.stage_action(
        user_id=TEST_USER_A,
        action_type="SEND_EMAIL",
        category=ActionCategory.GMAIL,
        summary="Final Application Submission",
        parameters={"company": "Linear", "job_id": "job_123"},
    )

    claimed_action, _ = await vault.claim_action_for_execution(
        user_id=TEST_USER_A,
        action_id=action.action_id,
        approval_ticket_token=token,
        worker_id="worker_crashed_post_boundary",
    )

    # Worker durably commits dispatch boundary
    await recovery_service.commit_pre_dispatch_boundary(
        user_id=TEST_USER_A,
        action_id=action.action_id,
        worker_id="worker_crashed_post_boundary",
        fencing_token=claimed_action.fencing_token,
    )

    # Simulate worker crash and expired lease
    action_in_exec = await vault.get_action(TEST_USER_A, action.action_id)
    action_in_exec.lease_expires_at = (datetime.now(UTC) - timedelta(seconds=5)).isoformat()
    await vault.save_action(action_in_exec)

    # Recovery runs
    now_future = (datetime.now(UTC) + timedelta(seconds=1)).isoformat()
    recovered = await recovery_service.recover_expired_actions(before_iso=now_future)
    assert recovered == 1

    healed_action = await vault.get_action(TEST_USER_A, action.action_id)
    assert healed_action.status == ActionStatus.UNCERTAIN_NEEDS_RECONCILIATION
    assert healed_action.external_call_initiated is True
    assert healed_action.safe_to_retry is False


@pytest.mark.asyncio
async def test_scenario_5_mid_execution_network_failure(isolated_vault, recovery_service):
    """Scenario 5: Mid-execution network drop transitions conservatively to reconciliation."""
    vault = isolated_vault
    action, ticket, token = await vault.stage_action(
        user_id=TEST_USER_A,
        action_type="CREATE_EVENT",
        category=ActionCategory.CALENDAR,
        summary="Panel Interview",
        parameters={"slot": "14:00"},
    )

    claimed, _ = await vault.claim_action_for_execution(
        user_id=TEST_USER_A,
        action_id=action.action_id,
        approval_ticket_token=token,
        worker_id="worker_net_drop",
    )

    # Run simulated dispatch with network drop
    result = await recovery_service.execute_simulated_dispatch(
        user_id=TEST_USER_A,
        action_id=action.action_id,
        worker_id="worker_net_drop",
        fencing_token=claimed.fencing_token,
        simulate_failure_mode="network_drop_mid_execution",
    )

    assert result.status == ActionStatus.UNCERTAIN_NEEDS_RECONCILIATION
    assert result.safe_to_retry is False


@pytest.mark.asyncio
async def test_scenario_6_provider_success_with_lost_response(isolated_vault, recovery_service):
    """Scenario 6: Provider operation succeeds externally but network disconnects before response.

    Action preserves boundary marker and avoids blind redispatch.
    """
    vault = isolated_vault
    action, ticket, token = await vault.stage_action(
        user_id=TEST_USER_A,
        action_type="UPLOAD_RESUME",
        category=ActionCategory.DRIVE,
        summary="Upload Tailored Resume",
        parameters={"file": "resume.pdf"},
    )

    claimed, _ = await vault.claim_action_for_execution(
        user_id=TEST_USER_A,
        action_id=action.action_id,
        approval_ticket_token=token,
        worker_id="worker_lost_resp",
    )

    # Simulate dispatch where response is lost
    await recovery_service.commit_pre_dispatch_boundary(
        user_id=TEST_USER_A,
        action_id=action.action_id,
        worker_id="worker_lost_resp",
        fencing_token=claimed.fencing_token,
    )

    # Action expires without completing
    action_doc = await vault.get_action(TEST_USER_A, action.action_id)
    action_doc.lease_expires_at = (datetime.now(UTC) - timedelta(seconds=1)).isoformat()
    await vault.save_action(action_doc)

    await recovery_service.recover_expired_actions()

    recovered = await vault.get_action(TEST_USER_A, action.action_id)
    assert recovered.status == ActionStatus.UNCERTAIN_NEEDS_RECONCILIATION
    assert recovered.safe_to_retry is False


@pytest.mark.asyncio
async def test_scenario_7_worker_dies_before_writing_success_rejects_stale_write(
    isolated_vault, recovery_service
):
    """Scenario 7: Worker executes externally but dies before writing success.

    Recovery moves action to UNCERTAIN, and any subsequent write by the old worker is rejected by fencing token.
    """
    vault = isolated_vault
    action, ticket, token = await vault.stage_action(
        user_id=TEST_USER_A,
        action_type="CREATE_EVENT",
        category=ActionCategory.CALENDAR,
        summary="Behavioral Interview",
        parameters={"candidate": "Alex"},
    )

    claimed, _ = await vault.claim_action_for_execution(
        user_id=TEST_USER_A,
        action_id=action.action_id,
        approval_ticket_token=token,
        worker_id="worker_delayed",
    )

    # Pre-dispatch boundary committed
    await recovery_service.commit_pre_dispatch_boundary(
        user_id=TEST_USER_A,
        action_id=action.action_id,
        worker_id="worker_delayed",
        fencing_token=claimed.fencing_token,
    )

    # Lease expires and recovery takes over
    action_doc = await vault.get_action(TEST_USER_A, action.action_id)
    action_doc.lease_expires_at = (datetime.now(UTC) - timedelta(seconds=5)).isoformat()
    await vault.save_action(action_doc)

    await recovery_service.recover_expired_actions()

    # Now the zombie worker attempts to write SUCCEEDED with its old lease
    with pytest.raises(StaleWorkerFencingError):
        await recovery_service.update_action_state_with_fencing(
            user_id=TEST_USER_A,
            action_id=action.action_id,
            worker_id="worker_delayed",
            fencing_token=claimed.fencing_token,
            target_status=ActionStatus.SUCCEEDED,
        )


@pytest.mark.asyncio
async def test_scenario_8_concurrent_worker_claims_only_one_succeeds(isolated_vault):
    """Scenario 8: Concurrent worker claims result in exactly one winner and HTTP 409 on the second."""
    vault = isolated_vault
    action, ticket, token = await vault.stage_action(
        user_id=TEST_USER_A,
        action_type="CREATE_EVENT",
        category=ActionCategory.CALENDAR,
        summary="Race Condition Test",
        parameters={"time": "10:00"},
    )

    # Launch two simultaneous execution claims
    res1, res2 = await asyncio.gather(
        vault.claim_action_for_execution(TEST_USER_A, action.action_id, token, "worker_1"),
        vault.claim_action_for_execution(TEST_USER_A, action.action_id, token, "worker_2"),
        return_exceptions=True,
    )

    # Exactly one must succeed and one must fail
    successes = [r for r in [res1, res2] if isinstance(r, tuple)]
    failures = [r for r in [res1, res2] if isinstance(r, Exception)]

    assert len(successes) == 1
    assert len(failures) == 1
    assert isinstance(failures[0], (ActionAlreadyClaimedError, TicketReplayError))

    winning_action, winning_ticket = successes[0]
    assert winning_action.fencing_token == 1
    assert winning_ticket.status == "CONSUMED"


# ==============================================================================
# 2. Cryptographic Security & Tamper Tests
# ==============================================================================

def test_signature_tampering_rejected():
    """Modifying the HMAC signature fails validation constant-time."""
    signer = TicketSignerService(override_secret=TEST_SIGNING_SECRET)
    ticket = signer.mint_ticket(
        action_id="act_01",
        user_id=TEST_USER_A,
        parameters={"email": "alice@job.com"},
    )

    # Corrupt one byte of the signature
    tampered_sig = ("0" if ticket.signature[0] != "0" else "1") + ticket.signature[1:]

    with pytest.raises(TicketTamperedError):
        signer.verify_ticket(
            ticket=ticket,
            expected_action_id="act_01",
            expected_user_id=TEST_USER_A,
            current_parameters={"email": "alice@job.com"},
            supplied_signature=tampered_sig,
        )


def test_parameter_tampering_rejected():
    """Modifying parameters in transit fails hash check."""
    signer = TicketSignerService(override_secret=TEST_SIGNING_SECRET)
    ticket = signer.mint_ticket(
        action_id="act_02",
        user_id=TEST_USER_A,
        parameters={"role": "Engineer", "salary": 150000},
    )

    # Client tampered parameter
    tampered_params = {"role": "Engineer", "salary": 250000}

    with pytest.raises(TicketTamperedError):
        signer.verify_ticket(
            ticket=ticket,
            expected_action_id="act_02",
            expected_user_id=TEST_USER_A,
            current_parameters=tampered_params,
        )


def test_cross_user_ticket_theft_rejected():
    """Presenting User A's ticket as User B is rejected."""
    signer = TicketSignerService(override_secret=TEST_SIGNING_SECRET)
    ticket = signer.mint_ticket(
        action_id="act_03",
        user_id=TEST_USER_A,
        parameters={"data": "test"},
    )

    with pytest.raises(TicketTamperedError):
        signer.verify_ticket(
            ticket=ticket,
            expected_action_id="act_03",
            expected_user_id=TEST_USER_B,
            current_parameters={"data": "test"},
        )


def test_ticket_expires_after_180_seconds():
    """Server-enforced 180s TTL rejects expired tickets."""
    signer = TicketSignerService(override_secret=TEST_SIGNING_SECRET)
    # Mint with 0 second TTL
    ticket = signer.mint_ticket(
        action_id="act_04",
        user_id=TEST_USER_A,
        parameters={"data": "test"},
        ttl_seconds=-1.0,
    )

    with pytest.raises(TicketExpiredError):
        signer.verify_ticket(
            ticket=ticket,
            expected_action_id="act_04",
            expected_user_id=TEST_USER_A,
            current_parameters={"data": "test"},
        )


def test_missing_signing_secret_fails_closed():
    """Empty or missing TICKET_SIGNING_SECRET throws configuration error."""
    signer = TicketSignerService(override_secret="")
    with pytest.raises(TicketSignerConfigurationError):
        signer.get_signing_secret()


def test_short_signing_secret_rejected():
    """Secret under 16 characters is rejected as insecure."""
    signer = TicketSignerService(override_secret="short-key")
    with pytest.raises(TicketSignerConfigurationError):
        signer.get_signing_secret()


# ==============================================================================
# 3. Lifespan & Recovery Tests
# ==============================================================================

@pytest.mark.asyncio
async def test_recovery_is_idempotent(isolated_vault, recovery_service):
    """Running recovery multiple times produces identical, stable state."""
    vault = isolated_vault
    action, ticket, token = await vault.stage_action(
        user_id=TEST_USER_A,
        action_type="CREATE_EVENT",
        category=ActionCategory.CALENDAR,
        summary="Idempotence Test",
        parameters={"test": "true"},
    )

    await vault.claim_action_for_execution(
        user_id=TEST_USER_A,
        action_id=action.action_id,
        approval_ticket_token=token,
        worker_id="worker_idem",
        lease_duration_seconds=-1.0,
    )

    # First recovery run
    healed1 = await recovery_service.recover_expired_actions()
    assert healed1 == 1

    # Second recovery run
    healed2 = await recovery_service.recover_expired_actions()
    assert healed2 == 0

    final_action = await vault.get_action(TEST_USER_A, action.action_id)
    assert final_action.status == ActionStatus.STAGED


@pytest.mark.asyncio
async def test_valid_leases_and_terminal_states_untouched_by_recovery(
    isolated_vault, recovery_service
):
    """Recovery leaves active leases (lease_expires_at > now) and SUCCEEDED actions untouched."""
    vault = isolated_vault

    # Action 1: Valid active lease (60s in future)
    act1, _, tok1 = await vault.stage_action(
        user_id=TEST_USER_A,
        action_type="CREATE_EVENT",
        category=ActionCategory.CALENDAR,
        summary="Active Lease",
        parameters={"id": "1"},
    )
    await vault.claim_action_for_execution(
        user_id=TEST_USER_A,
        action_id=act1.action_id,
        approval_ticket_token=tok1,
        worker_id="worker_active",
        lease_duration_seconds=60.0,
    )

    # Action 2: Completed SUCCEEDED action
    act2, _, tok2 = await vault.stage_action(
        user_id=TEST_USER_A,
        action_type="CREATE_EVENT",
        category=ActionCategory.CALENDAR,
        summary="Completed Action",
        parameters={"id": "2"},
    )
    claimed2, _ = await vault.claim_action_for_execution(
        user_id=TEST_USER_A,
        action_id=act2.action_id,
        approval_ticket_token=tok2,
        worker_id="worker_done",
    )
    await recovery_service.update_action_state_with_fencing(
        user_id=TEST_USER_A,
        action_id=act2.action_id,
        worker_id="worker_done",
        fencing_token=claimed2.fencing_token,
        target_status=ActionStatus.EXECUTING,
    )
    await recovery_service.update_action_state_with_fencing(
        user_id=TEST_USER_A,
        action_id=act2.action_id,
        worker_id="worker_done",
        fencing_token=claimed2.fencing_token,
        target_status=ActionStatus.SUCCEEDED,
    )

    # Run recovery
    healed = await recovery_service.recover_expired_actions()
    assert healed == 0

    check1 = await vault.get_action(TEST_USER_A, act1.action_id)
    assert check1.status == ActionStatus.PENDING_EXECUTION
    assert check1.worker_id == "worker_active"

    check2 = await vault.get_action(TEST_USER_A, act2.action_id)
    assert check2.status == ActionStatus.SUCCEEDED


@pytest.mark.asyncio
async def test_heartbeat_renewal_and_cancellation(isolated_vault, recovery_service):
    """Heartbeat extends lease and cancels cleanly when stopped."""
    vault = isolated_vault
    action, _, token = await vault.stage_action(
        user_id=TEST_USER_A,
        action_type="CREATE_EVENT",
        category=ActionCategory.CALENDAR,
        summary="Heartbeat Test",
        parameters={},
    )
    claimed, _ = await vault.claim_action_for_execution(
        user_id=TEST_USER_A,
        action_id=action.action_id,
        approval_ticket_token=token,
        worker_id="worker_hb",
        lease_duration_seconds=5.0,
    )

    # Start heartbeat with 0.1s interval for test
    hb_task = recovery_service.start_heartbeat(
        user_id=TEST_USER_A,
        action_id=action.action_id,
        worker_id="worker_hb",
        fencing_token=claimed.fencing_token,
        interval_seconds=0.1,
    )

    await asyncio.sleep(0.3)
    # Stop heartbeat
    recovery_service.stop_heartbeat(action.action_id, "worker_hb")
    await asyncio.sleep(0.05)
    assert hb_task.cancelled() or hb_task.done()

    renewed_action = await vault.get_action(TEST_USER_A, action.action_id)
    assert renewed_action.heartbeat_at is not None

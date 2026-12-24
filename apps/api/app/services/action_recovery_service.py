"""Worker Leasing, Heartbeats, Fencing Tokens & Crash Recovery Engine (Phase 3).

Enforces:
1. 60-second worker lease & 15-second heartbeat intervals.
2. Monotonic fencing tokens: stale workers cannot overwrite newer worker states.
3. Pre-dispatch boundary commitment: external_call_initiated = True committed durably
   BEFORE simulated provider operations execute.
4. Startup crash recovery & periodic background sweeper:
   - Case A (external_call_initiated == False): safely reset to STAGED (fresh ticket required).
   - Case B (external_call_initiated == True): transition to UNCERTAIN_NEEDS_RECONCILIATION (zero blind retries).
"""

import asyncio
from datetime import UTC, datetime, timedelta
import logging
from typing import Any, Optional

from app.schemas.action_intent import (
    ActionIntentDocument,
    ActionStatus,
    is_valid_action_transition,
)
from app.services.action_vault_service import (
    ActionVaultError,
    action_vault_service,
)

logger = logging.getLogger("jobFinder.ai.action_recovery")

HEARTBEAT_INTERVAL_SECONDS = 15.0  # 15s heartbeat interval (V4 specification)
LEASE_RENEWAL_EXTENSION_SECONDS = 60.0  # 60s lease extension
SWEEPER_INTERVAL_SECONDS = 60.0  # 60s periodic sweeper


class StaleWorkerFencingError(ActionVaultError):
    """Raised when a worker attempts a state write with an invalid lease or stale fencing token."""

    pass


class ActionRecoveryService:
    """Orchestrates worker leases, heartbeats, pre-dispatch boundary, and crash recovery."""

    def __init__(self):
        self._sweeper_task: Optional[asyncio.Task] = None
        self._active_heartbeats: dict[str, asyncio.Task] = {}

    # --- Fencing Token Validation & State Mutations ---

    async def update_action_state_with_fencing(
        self,
        user_id: str,
        action_id: str,
        worker_id: str,
        fencing_token: int,
        target_status: ActionStatus,
        error_category: Optional[str] = None,
        failure_reason: Optional[str] = None,
        safe_to_retry: bool = False,
        provider_event_id: Optional[str] = None,
        external_link: Optional[str] = None,
    ) -> ActionIntentDocument:
        """Mutate action status strictly validating worker lease and fencing token."""
        action = await action_vault_service.get_action(user_id, action_id)
        if not action:
            raise ActionVaultError(f"Action '{action_id}' not found.")

        # 1. Validate worker ownership
        if action.worker_id != worker_id:
            logger.warning(
                f"[FENCING_REJECT] Worker mismatch for action {action_id}. "
                f"current={action.worker_id}, caller={worker_id}"
            )
            raise StaleWorkerFencingError(
                f"Worker '{worker_id}' is no longer the valid lease owner for action '{action_id}'."
            )

        # 2. Validate fencing token (monotonic check)
        if action.fencing_token != fencing_token:
            logger.warning(
                f"[FENCING_REJECT] Fencing token mismatch for action {action_id}. "
                f"current={action.fencing_token}, caller={fencing_token}"
            )
            raise StaleWorkerFencingError(
                f"Stale fencing token {fencing_token}. Current valid token is {action.fencing_token}."
            )

        # 3. Validate lease expiration
        now_dt = datetime.now(UTC)
        if action.lease_expires_at:
            lease_exp_dt = datetime.fromisoformat(action.lease_expires_at)
            if now_dt > lease_exp_dt:
                logger.warning(f"[LEASE_EXPIRED] Worker {worker_id} lease expired at {action.lease_expires_at}")
                raise StaleWorkerFencingError(f"Worker '{worker_id}' lease expired for action '{action_id}'.")

        # 4. Validate legal state transition
        if not is_valid_action_transition(action.status, target_status):
            logger.warning(f"[TRANSITION_REJECT] Cannot transition {action.status} -> {target_status}")
            raise ActionVaultError(
                f"Illegal lifecycle transition from '{action.status}' to '{target_status}'."
            )

        # Mutate action
        now_iso = now_dt.isoformat()
        action.status = target_status
        action.updated_at = now_iso

        if target_status in (ActionStatus.SUCCEEDED, ActionStatus.FAILED):
            action.completed_at = now_iso

        if error_category:
            action.last_error_category = error_category
        if failure_reason:
            action.failure_reason = failure_reason
        action.safe_to_retry = safe_to_retry

        if provider_event_id:
            action.provider_event_id = provider_event_id
        if external_link:
            action.external_link = external_link

        action.audit_log.append(
            {
                "event": f"STATUS_CHANGED_{target_status.value}",
                "worker_id": worker_id,
                "fencing_token": fencing_token,
                "timestamp": now_iso,
            }
        )

        await action_vault_service.save_action(action)
        logger.info(f"[ACTION_MUTATED] Action {action_id} transitioned to {target_status.value} by worker {worker_id}")
        return action

    # --- Pre-Dispatch Boundary Commitment ---

    async def commit_pre_dispatch_boundary(
        self,
        user_id: str,
        action_id: str,
        worker_id: str,
        fencing_token: int,
    ) -> ActionIntentDocument:
        """Durable pre-dispatch commitment.

        Commits status=EXECUTING and external_call_initiated=True durably
        BEFORE any provider operation begins.
        """
        action = await action_vault_service.get_action(user_id, action_id)
        if not action:
            raise ActionVaultError(f"Action '{action_id}' not found.")

        # Fencing and lease checks
        if action.worker_id != worker_id or action.fencing_token != fencing_token:
            raise StaleWorkerFencingError("Cannot commit pre-dispatch boundary with stale worker/token.")

        now_iso = datetime.now(UTC).isoformat()
        action.status = ActionStatus.EXECUTING
        action.external_call_initiated = True
        action.updated_at = now_iso
        action.audit_log.append(
            {
                "event": "PRE_DISPATCH_BOUNDARY_COMMITTED",
                "worker_id": worker_id,
                "fencing_token": fencing_token,
                "timestamp": now_iso,
            }
        )

        await action_vault_service.save_action(action)
        logger.info(f"[PRE_DISPATCH_COMMITTED] Action {action_id} dispatch boundary locked (worker={worker_id})")
        return action

    # --- Heartbeat Manager ---

    async def renew_worker_lease(
        self,
        user_id: str,
        action_id: str,
        worker_id: str,
        fencing_token: int,
        extension_seconds: float = LEASE_RENEWAL_EXTENSION_SECONDS,
    ) -> bool:
        """Extend lease_expires_at by 60 seconds if worker holds valid ownership."""
        action = await action_vault_service.get_action(user_id, action_id)
        if not action:
            return False

        if action.worker_id != worker_id or action.fencing_token != fencing_token:
            logger.warning(f"[HEARTBEAT_LOST] Worker {worker_id} lost ownership of action {action_id}")
            return False

        if action.status not in (ActionStatus.PENDING_EXECUTION, ActionStatus.EXECUTING):
            # Action has already completed or transitioned; stop heartbeat
            return False

        now_dt = datetime.now(UTC)
        new_lease_exp = (now_dt + timedelta(seconds=extension_seconds)).isoformat()
        action.lease_expires_at = new_lease_exp
        action.heartbeat_at = now_dt.isoformat()
        action.updated_at = now_dt.isoformat()

        await action_vault_service.save_action(action)
        logger.debug(f"[HEARTBEAT_RENEWED] Action {action_id} lease extended to {new_lease_exp}")
        return True

    def start_heartbeat(
        self,
        user_id: str,
        action_id: str,
        worker_id: str,
        fencing_token: int,
        interval_seconds: float = HEARTBEAT_INTERVAL_SECONDS,
    ) -> asyncio.Task:
        """Start background 15-second heartbeat renewal loop."""
        async def _heartbeat_loop():
            try:
                while True:
                    await asyncio.sleep(interval_seconds)
                    renewed = await self.renew_worker_lease(
                        user_id=user_id,
                        action_id=action_id,
                        worker_id=worker_id,
                        fencing_token=fencing_token,
                    )
                    if not renewed:
                        break
            except asyncio.CancelledError:
                pass
            except Exception as e:
                logger.error(f"[HEARTBEAT_ERROR] Heartbeat loop error for action {action_id}: {e}")

        task = asyncio.create_task(_heartbeat_loop())
        self._active_heartbeats[f"{action_id}:{worker_id}"] = task
        return task

    def stop_heartbeat(self, action_id: str, worker_id: str) -> None:
        """Cleanly cancel and remove an active heartbeat task."""
        key = f"{action_id}:{worker_id}"
        task = self._active_heartbeats.pop(key, None)
        if task and not task.done():
            task.cancel()

    # --- Simulated Neutral Execution Dispatcher (Phase 3 Boundary) ---

    async def execute_simulated_dispatch(
        self,
        user_id: str,
        action_id: str,
        worker_id: str,
        fencing_token: int,
        simulate_failure_mode: Optional[str] = None,
    ) -> ActionIntentDocument:
        """Execute simulated neutral provider dispatch adhering to Phase 3 sequence:

        1. Commit pre-dispatch boundary (external_call_initiated = True).
        2. Execute simulated neutral operation (NO external API calls in Phase 3!).
        3. If successful: commit SUCCEEDED with valid worker and fencing token.
        4. If failure simulated: transition conservatively according to boundary state.
        """
        # Start heartbeat
        self.start_heartbeat(user_id, action_id, worker_id, fencing_token)

        try:
            # Step 1: Pre-dispatch boundary commit
            if simulate_failure_mode == "crash_before_dispatch":
                # Simulated crash prior to setting external_call_initiated
                raise RuntimeError("Simulated crash prior to dispatch boundary commitment.")

            await self.commit_pre_dispatch_boundary(user_id, action_id, worker_id, fencing_token)

            # Step 2: Simulated operation
            if simulate_failure_mode == "crash_after_dispatch":
                # Simulated crash after external_call_initiated=True
                raise RuntimeError("Simulated crash after dispatch boundary committed.")

            if simulate_failure_mode == "network_drop_mid_execution":
                # Network dropped while waiting for external response
                await self.update_action_state_with_fencing(
                    user_id=user_id,
                    action_id=action_id,
                    worker_id=worker_id,
                    fencing_token=fencing_token,
                    target_status=ActionStatus.UNCERTAIN_NEEDS_RECONCILIATION,
                    failure_reason="Network response dropped after dispatch boundary crossed.",
                    safe_to_retry=False,
                )
                return await action_vault_service.get_action(user_id, action_id)  # type: ignore

            if simulate_failure_mode == "worker_dies_before_writing_success":
                # Worker completes external operation but dies before updating database to SUCCEEDED
                logger.info(f"[SIMULATION] Action {action_id} succeeded externally, but worker died before DB update")
                return await action_vault_service.get_action(user_id, action_id)  # type: ignore

            # Step 3: Success commit
            simulated_event_id = f"sim_evt_{action_id[-8:]}"
            return await self.update_action_state_with_fencing(
                user_id=user_id,
                action_id=action_id,
                worker_id=worker_id,
                fencing_token=fencing_token,
                target_status=ActionStatus.SUCCEEDED,
                provider_event_id=simulated_event_id,
                external_link=f"https://jobfinder.local/simulated/{action_id}",
            )
        finally:
            self.stop_heartbeat(action_id, worker_id)

    # --- Crash Recovery: Startup Scanner & Periodic Sweeper ---

    async def recover_expired_actions(self, before_iso: Optional[str] = None) -> int:
        """Scan for expired worker leases and apply Phase 3 recovery rules:

        Case A (external_call_initiated == False):
            - Reset to STAGED.
            - Consumed ticket remains consumed (fresh approval required).
        Case B (external_call_initiated == True):
            - Transition to UNCERTAIN_NEEDS_RECONCILIATION.
            - Zero blind retries.
        """
        check_time = before_iso or datetime.now(UTC).isoformat()
        expired_list = await action_vault_service.list_expired_actions(before_iso=check_time)
        recovered_count = 0

        for action in expired_list:
            now_iso = datetime.now(UTC).isoformat()
            prev_worker = action.worker_id
            prev_status = action.status

            if not action.external_call_initiated:
                # Case A: Dispatch boundary not crossed -> safely return to STAGED
                action.status = ActionStatus.STAGED
                action.worker_id = None
                action.lease_expires_at = None
                action.updated_at = now_iso
                action.failure_reason = "Execution lease expired before dispatch; returned to STAGED (re-approval required)."
                action.safe_to_retry = True
                action.audit_log.append(
                    {
                        "event": "RECOVERED_TO_STAGED",
                        "prev_worker": prev_worker,
                        "prev_status": prev_status.value if hasattr(prev_status, "value") else str(prev_status),
                        "timestamp": now_iso,
                    }
                )
                await action_vault_service.save_action(action)
                recovered_count += 1
                logger.info(
                    f"[RECOVERY_CASE_A] Action {action.action_id} recovered to STAGED (orphaned by {prev_worker})"
                )
            else:
                # Case B: Dispatch boundary crossed -> transition to UNCERTAIN_NEEDS_RECONCILIATION
                action.status = ActionStatus.UNCERTAIN_NEEDS_RECONCILIATION
                action.worker_id = None
                action.lease_expires_at = None
                action.updated_at = now_iso
                action.failure_reason = "Worker lease expired after dispatch boundary was crossed. Reconciliation required."
                action.safe_to_retry = False
                action.audit_log.append(
                    {
                        "event": "RECOVERED_TO_UNCERTAIN",
                        "prev_worker": prev_worker,
                        "prev_status": prev_status.value if hasattr(prev_status, "value") else str(prev_status),
                        "timestamp": now_iso,
                    }
                )
                await action_vault_service.save_action(action)
                recovered_count += 1
                logger.warning(
                    f"[RECOVERY_CASE_B] Action {action.action_id} moved to UNCERTAIN_NEEDS_RECONCILIATION (orphaned by {prev_worker})"
                )

        return recovered_count

    async def run_startup_recovery(self) -> int:
        """Scan and heal orphaned leases during application boot."""
        logger.info("[STARTUP_RECOVERY] Running Action Vault startup crash recovery scanner...")
        try:
            count = await self.recover_expired_actions()
            logger.info(f"[STARTUP_RECOVERY] Startup recovery complete. Healed {count} orphaned actions.")
            return count
        except Exception as e:
            logger.error(f"[STARTUP_RECOVERY_ERROR] Error running startup crash recovery: {e}", exc_info=True)
            return 0

    async def start_periodic_sweeper(self, interval_seconds: float = SWEEPER_INTERVAL_SECONDS) -> None:
        """Run periodic background lease cleanup sweeper."""
        logger.info(f"[SWEEPER_STARTED] Action Vault background sweeper active (interval={interval_seconds}s)")
        try:
            while True:
                await asyncio.sleep(interval_seconds)
                try:
                    count = await self.recover_expired_actions()
                    if count > 0:
                        logger.info(f"[SWEEPER_HEALED] Periodic sweeper healed {count} expired leases.")
                except Exception as e:
                    logger.error(f"[SWEEPER_CYCLE_ERROR] Error during periodic recovery sweep: {e}")
        except asyncio.CancelledError:
            logger.info("[SWEEPER_STOPPED] Action Vault background sweeper stopped cleanly.")


action_recovery_service = ActionRecoveryService()

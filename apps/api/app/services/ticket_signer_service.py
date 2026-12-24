"""Cryptographic Approval Ticket Signer & Verification Service (Phase 3).

Enforces:
1. HMAC-SHA256 cryptographic binding over ticket ID, action ID, user ID, params hash, and expiry.
2. Deterministic canonical JSON parameter serialization and SHA-256 hashing.
3. Strict 180-second server-enforced TTL.
4. Constant-time signature comparison (prevents timing side-channel attacks).
5. Fail-closed security when TICKET_SIGNING_SECRET is unconfigured.
"""

from datetime import UTC, datetime, timedelta
import hashlib
import hmac
import json
import logging
import uuid
from typing import Any, Optional

from app.core.config import settings
from app.schemas.action_intent import ApprovalTicketDocument

logger = logging.getLogger("jobFinder.ai.ticket_signer")

TICKET_VERSION = "v1"
TICKET_PURPOSE = "action_approval"
DEFAULT_TICKET_TTL_SECONDS = 180.0  # 180-second TTL (V4 specification)
MIN_SECRET_LENGTH = 16


class TicketSignerError(Exception):
    """Base exception for ticket signing and verification errors."""

    pass


class TicketSignerConfigurationError(TicketSignerError):
    """Raised when TICKET_SIGNING_SECRET is missing, empty, or insecure."""

    pass


class TicketVerificationError(TicketSignerError):
    """Raised when ticket signature, parameters, user, or expiration fails validation."""

    pass


class TicketExpiredError(TicketVerificationError):
    """Raised when a ticket is presented after its expires_at timestamp."""

    pass


class TicketTamperedError(TicketVerificationError):
    """Raised when signature, parameters, user, or action binding has been modified."""

    pass


class TicketSignerService:
    """Manages deterministic parameter hashing and HMAC-SHA256 ticket generation & verification."""

    def __init__(self, override_secret: Optional[str] = None):
        self._override_secret = override_secret

    def get_signing_secret(self) -> bytes:
        """Retrieve and validate the dedicated ticket signing secret.

        Fails closed if missing, empty, or under 16 characters.
        Never logs or exposes secret values.
        """
        secret = self._override_secret or settings.TICKET_SIGNING_SECRET or ""
        secret = secret.strip()
        if not secret:
            raise TicketSignerConfigurationError(
                "TICKET_SIGNING_SECRET is not configured. The Action Vault requires a dedicated "
                "high-entropy secret (at least 16 bytes) to issue and verify approval tickets."
            )
        if len(secret) < MIN_SECRET_LENGTH:
            raise TicketSignerConfigurationError(
                f"TICKET_SIGNING_SECRET is too short ({len(secret)} chars). Must be at least {MIN_SECRET_LENGTH} chars."
            )
        return secret.encode("utf-8")

    def canonical_serialize(self, parameters: dict[str, Any]) -> str:
        """Deterministic canonical JSON serialization of action parameters.

        Guarantees:
        - Sorted keys at all nested levels.
        - Strict separators (',', ':') with no extraneous whitespace.
        - Consistent Unicode handling (ensure_ascii=True).
        - Rejection of NaN, Infinity, sets, and non-serializable objects.
        """
        if not isinstance(parameters, dict):
            raise TicketSignerError("Parameters must be a dictionary.")

        try:
            return json.dumps(
                parameters,
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=True,
                allow_nan=False,
            )
        except (ValueError, TypeError) as e:
            raise TicketSignerError(f"Parameters cannot be canonically serialized: {e}") from e

    def compute_params_hash(self, parameters: dict[str, Any]) -> str:
        """Compute SHA-256 hex digest of canonically serialized parameters."""
        canonical_str = self.canonical_serialize(parameters)
        return hashlib.sha256(canonical_str.encode("utf-8")).hexdigest()

    def _build_signing_payload(
        self,
        ticket_id: str,
        action_id: str,
        user_id: str,
        params_hash: str,
        issued_at: str,
        expires_at: str,
        version: str = TICKET_VERSION,
        purpose: str = TICKET_PURPOSE,
    ) -> str:
        """Construct the canonical signing payload binding all immutable ticket attributes."""
        return f"{version}:{ticket_id}:{action_id}:{user_id}:{params_hash}:{issued_at}:{expires_at}:{purpose}"

    def compute_signature(
        self,
        ticket_id: str,
        action_id: str,
        user_id: str,
        params_hash: str,
        issued_at: str,
        expires_at: str,
        version: str = TICKET_VERSION,
        purpose: str = TICKET_PURPOSE,
        secret_override: Optional[bytes] = None,
    ) -> str:
        """Generate HMAC-SHA256 signature for ticket payload."""
        secret_key = secret_override or self.get_signing_secret()
        payload = self._build_signing_payload(
            ticket_id=ticket_id,
            action_id=action_id,
            user_id=user_id,
            params_hash=params_hash,
            issued_at=issued_at,
            expires_at=expires_at,
            version=version,
            purpose=purpose,
        )
        return hmac.new(secret_key, payload.encode("utf-8"), hashlib.sha256).hexdigest()

    def mint_ticket(
        self,
        action_id: str,
        user_id: str,
        parameters: dict[str, Any],
        ttl_seconds: float = DEFAULT_TICKET_TTL_SECONDS,
        ticket_id: Optional[str] = None,
    ) -> ApprovalTicketDocument:
        """Mint a fresh, strongly-typed ApprovalTicketDocument for a staged action."""
        t_id = ticket_id or f"tkt_{uuid.uuid4().hex}"
        params_hash = self.compute_params_hash(parameters)

        now_dt = datetime.now(UTC)
        issued_at = now_dt.isoformat()
        expires_at = (now_dt + timedelta(seconds=ttl_seconds)).isoformat()

        sig = self.compute_signature(
            ticket_id=t_id,
            action_id=action_id,
            user_id=user_id,
            params_hash=params_hash,
            issued_at=issued_at,
            expires_at=expires_at,
            version=TICKET_VERSION,
            purpose=TICKET_PURPOSE,
        )

        return ApprovalTicketDocument(
            ticket_id=t_id,
            action_id=action_id,
            user_id=user_id,
            params_hash=params_hash,
            signature=sig,
            issued_at=issued_at,
            expires_at=expires_at,
            status="ACTIVE",
            version=TICKET_VERSION,
            purpose=TICKET_PURPOSE,
        )

    def serialize_ticket_token(self, ticket: ApprovalTicketDocument) -> str:
        """Format ticket token for client presentation (tkt_{ticket_id}.{signature})."""
        return f"{ticket.ticket_id}.{ticket.signature}"

    def parse_ticket_token(self, token: str) -> tuple[str, str]:
        """Extract (ticket_id, signature) from client-supplied ticket token."""
        parts = token.strip().split(".")
        if len(parts) != 2:
            raise TicketVerificationError("Malformed ticket token format. Expected '<ticket_id>.<signature>'.")
        return parts[0], parts[1]

    def verify_ticket(
        self,
        ticket: ApprovalTicketDocument,
        expected_action_id: str,
        expected_user_id: str,
        current_parameters: dict[str, Any],
        supplied_signature: Optional[str] = None,
        clock_skew_seconds: float = 0.0,
    ) -> bool:
        """Verify ticket signature, parameters, user identity, action ID, and expiration.

        Fails closed on any discrepancy:
        - Signature mismatch
        - User ID mismatch
        - Action ID mismatch
        - Parameters tampered (hash mismatch)
        - Ticket expired
        - Ticket already consumed or revoked
        """
        # 1. User binding check
        if ticket.user_id != expected_user_id:
            logger.warning(
                f"[TICKET_VERIFY_FAIL] User mismatch. ticket_user={ticket.user_id}, expected={expected_user_id}"
            )
            raise TicketTamperedError("Ticket was issued for a different user identity.")

        # 2. Action binding check
        if ticket.action_id != expected_action_id:
            logger.warning(
                f"[TICKET_VERIFY_FAIL] Action mismatch. ticket_action={ticket.action_id}, expected={expected_action_id}"
            )
            raise TicketTamperedError("Ticket was issued for a different action ID.")

        # 3. Status check
        if ticket.status == "CONSUMED":
            raise TicketVerificationError("Ticket has already been consumed (single-use constraint).")
        if ticket.status in ("EXPIRED", "REVOKED"):
            raise TicketVerificationError(f"Ticket is not active (status: {ticket.status}).")

        # 4. Expiration check
        try:
            exp_dt = datetime.fromisoformat(ticket.expires_at)
        except Exception as e:
            raise TicketVerificationError(f"Invalid ticket expires_at timestamp: {e}")

        now_utc = datetime.now(UTC)
        if now_utc > (exp_dt + timedelta(seconds=clock_skew_seconds)):
            raise TicketExpiredError(f"Approval ticket expired at {ticket.expires_at} UTC.")

        # 5. Parameter hash check (Truth-Lock against parameter tampering)
        current_hash = self.compute_params_hash(current_parameters)
        if not hmac.compare_digest(ticket.params_hash, current_hash):
            logger.warning(
                f"[TICKET_VERIFY_FAIL] Parameter hash mismatch. ticket_hash={ticket.params_hash}, current_hash={current_hash}"
            )
            raise TicketTamperedError("Parameters have been modified since approval ticket was issued.")

        # 6. Signature check (constant-time verification)
        sig_to_verify = supplied_signature or ticket.signature
        expected_sig = self.compute_signature(
            ticket_id=ticket.ticket_id,
            action_id=ticket.action_id,
            user_id=ticket.user_id,
            params_hash=ticket.params_hash,
            issued_at=ticket.issued_at,
            expires_at=ticket.expires_at,
            version=ticket.version,
            purpose=ticket.purpose,
        )

        if not hmac.compare_digest(sig_to_verify, expected_sig):
            logger.warning("[TICKET_VERIFY_FAIL] Cryptographic HMAC-SHA256 signature verification failed.")
            raise TicketTamperedError("Invalid cryptographic approval ticket signature.")

        return True


ticket_signer_service = TicketSignerService()

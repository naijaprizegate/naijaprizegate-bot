# ======================================================
# services/trivia_payment_recovery_worker.py
# =====================================================

"""
Safe Flutterwave recovery worker for Trivia payments.

This module:
- Processes only existing payments-table records.
- Independently verifies transactions with Flutterwave.
- Checks local payment details and user ownership.
- Uses lease fencing to prevent stale workers from crediting.
- Commits Trivia credit and recovery status atomically.

It does not start a scheduler or enqueue recovery jobs.
"""

import logging
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from models import Payment, PaymentRecoveryJob, User
from services.flutterwave_client import verify_payment
from services.trivia_payments import finalize_trivia_payment


logger = logging.getLogger(__name__)

MAX_VERIFICATION_ATTEMPTS = 8
MAX_RETRY_DELAY_SECONDS = 21600


def _manual_review(job: PaymentRecoveryJob, reason: str) -> str:
    job.recovery_status = "manual_review"
    job.last_error = str(reason)[:1000]
    job.lease_expires_at = None
    job.updated_at = datetime.now(timezone.utc)
    return "manual_review"


def _retry_or_review(
    job: PaymentRecoveryJob,
    reason: str,
) -> str:
    if job.attempt_count >= MAX_VERIFICATION_ATTEMPTS:
        return _manual_review(
            job,
            f"Maximum verification attempts reached: {reason}",
        )

    delay = min(
        300 * (2 ** max(job.attempt_count - 1, 0)),
        MAX_RETRY_DELAY_SECONDS,
    )

    now = datetime.now(timezone.utc)

    job.recovery_status = "retry"
    job.next_attempt_at = now + timedelta(seconds=delay)
    job.last_error = str(reason)[:1000]
    job.lease_expires_at = None
    job.updated_at = now

    return "retry"


async def process_trivia_recovery_job(
    session: AsyncSession,
    claimed_job: dict,
) -> str:
    """
    Process one previously claimed recovery job.

    The session must not have an active transaction when this
    function is called.

    Returns:
        recovered
        retry
        manual_review
        stale_lease
    """

    job_id = claimed_job.get("id")
    reference = claimed_job.get("payment_reference")
    claimed_lease = claimed_job.get("lease_expires_at")

    if not job_id or not reference or not claimed_lease:
        raise ValueError(
            "Claimed job is missing its ID, reference or lease."
        )

    # Contact Flutterwave outside the database transaction.
    try:
        verification = await verify_payment(reference)
    except Exception as exc:
        logger.exception(
            "Unexpected Flutterwave verification error for %s",
            reference,
        )
        verification = {
            "status": "error",
            "error": str(exc),
        }

    # Reopen the database transaction and prove that this worker
    # still owns the exact lease it originally received.
    async with session.begin():

        result = await session.execute(
            select(PaymentRecoveryJob)
            .where(
                PaymentRecoveryJob.id == job_id,
                PaymentRecoveryJob.recovery_status == "processing",
                PaymentRecoveryJob.lease_expires_at == claimed_lease,
                PaymentRecoveryJob.lease_expires_at > func.now(),
            )
            .with_for_update()
        )

        job = result.scalar_one_or_none()

        if not job:
            logger.warning(
                "Recovery job %s no longer has a valid lease.",
                job_id,
            )
            return "stale_lease"

        # This first implementation supports Trivia only.
        if job.local_payment_source != "payments":
            return _manual_review(
                job,
                "Automatic recovery is currently enabled for Trivia only.",
            )

        if job.provider.strip().lower() not in (
            "flutterwave",
            "flw",
        ):
            return _manual_review(
                job,
                "Recovery job does not identify Flutterwave.",
            )

        if reference != job.payment_reference:
            return _manual_review(
                job,
                "Claimed reference does not match the recovery job.",
            )

        verification_status = str(
            verification.get("status", "")
        ).strip().lower()

        # Temporary errors and not-found responses are not proof
        # that a customer was not charged.
        if verification_status in (
            "error",
            "not_found",
            "pending",
        ):
            return _retry_or_review(
                job,
                verification.get(
                    "error",
                    f"Flutterwave verification status: {verification_status}",
                ),
            )

        if verification_status != "successful":
            return _manual_review(
                job,
                f"Flutterwave returned status: {verification_status}",
            )

        verified_reference = verification.get("tx_ref")
        provider_transaction_id = verification.get("flw_tx_id")

        if verified_reference != reference:
            return _manual_review(
                job,
                "Flutterwave transaction reference mismatch.",
            )

        if not provider_transaction_id:
            return _manual_review(
                job,
                "Flutterwave transaction ID is missing.",
            )

        try:
            verified_amount = Decimal(
                str(verification.get("amount"))
            )
        except (InvalidOperation, TypeError, ValueError):
            return _manual_review(
                job,
                "Flutterwave returned an invalid transaction amount.",
            )

        if not verified_amount.is_finite() or verified_amount <= 0:
            return _manual_review(
                job,
                "Flutterwave transaction amount is invalid.",
            )

        verified_currency = str(
            verification.get("currency") or ""
        ).strip().upper()

        if not verified_currency:
            return _manual_review(
                job,
                "Flutterwave transaction currency is missing.",
            )

        # Lock the original local payment. Never create a replacement.
        payment_result = await session.execute(
            select(Payment)
            .where(Payment.tx_ref == reference)
            .with_for_update()
        )

        payment = payment_result.scalar_one_or_none()

        if not payment:
            return _manual_review(
                job,
                "Original local payment record was not found.",
            )

        if payment.tx_ref != reference:
            return _manual_review(
                job,
                "Local payment reference mismatch.",
            )

        if str(payment.payment_provider or "").strip().lower() not in (
            "flutterwave",
            "flw",
        ):
            return _manual_review(
                job,
                "Local payment does not explicitly identify Flutterwave.",
            )

        if payment.payment_type_code != "TRIVIA_PLAY":
            return _manual_review(
                job,
                "Local payment is not a Trivia purchase.",
            )

        if str(payment.status or "").strip().upper() not in (
            "PENDING",
            "EXPIRED",
        ):
            return _manual_review(
                job,
                f"Local payment status is {payment.status}; manual inspection required.",
            )

        if payment.credited_at is not None:
            return _manual_review(
                job,
                "Local payment already has a credit timestamp.",
            )

        if (
            payment.gateway_transaction_id
            and str(payment.gateway_transaction_id)
            != str(provider_transaction_id)
        ):
            return _manual_review(
                job,
                "Existing gateway transaction ID conflicts with Flutterwave.",
            )

        try:
            local_amount = Decimal(str(payment.amount))
        except (InvalidOperation, TypeError, ValueError):
            return _manual_review(
                job,
                "Local payment amount is invalid.",
            )

        if not local_amount.is_finite():
            return _manual_review(
                job,
                "Local payment amount is not finite.",
            )

        if local_amount != verified_amount:
            return _manual_review(
                job,
                f"Amount mismatch: local={local_amount}, "
                f"Flutterwave={verified_amount}.",
            )

        # Trivia packages must have whole-number amounts because
        # the existing finalizer accepts an integer amount.
        if local_amount != local_amount.to_integral_value():
            return _manual_review(
                job,
                "Trivia payment amount is not a whole number.",
            )

        local_currency = str(
            payment.currency or ""
        ).strip().upper()

        if local_currency != verified_currency:
            return _manual_review(
                job,
                f"Currency mismatch: local={local_currency}, "
                f"Flutterwave={verified_currency}.",
            )

        if job.provider_transaction_id and (
            str(job.provider_transaction_id)
            != str(provider_transaction_id)
        ):
            return _manual_review(
                job,
                "Recovery job contains a conflicting provider transaction ID.",
            )

        # Confirm both internal user ID and Telegram ID.
        user_result = await session.execute(
            select(User).where(
                User.id == payment.user_id,
                User.tg_id == payment.tg_id,
            )
        )

        user = user_result.scalar_one_or_none()

        if not user:
            return _manual_review(
                job,
                "Existing payment owner could not be verified.",
            )

        # Reuse the existing finalizer only after every check above.
        # It does not commit, so its credit remains part of this
        # same transaction as the recovery-job update.
        did_credit_now, finalized_payment, tries = (
            await finalize_trivia_payment(
                session,
                tx_ref=reference,
                amount=int(local_amount),
                tg_id=int(user.tg_id),
                username=user.username,
                flw_tx_id=str(provider_transaction_id),
            )
        )

        if not did_credit_now or not finalized_payment:
            return _manual_review(
                job,
                "Trivia finalizer did not issue a new credit. "
                "Manual inspection required.",
            )

        # Final lease-fenced update. If this worker no longer owns
        # the original, unexpired lease, the update affects zero rows.
        # Raising an exception then rolls back the Trivia credit too.
        recovery_update = await session.execute(
            update(PaymentRecoveryJob)
            .where(
                PaymentRecoveryJob.id == job_id,
                PaymentRecoveryJob.recovery_status == "processing",
                PaymentRecoveryJob.lease_expires_at == claimed_lease,
                PaymentRecoveryJob.lease_expires_at > func.now(),
            )
            .values(
                recovery_status="recovered",
                provider_transaction_id=str(provider_transaction_id),
                verified_amount=verified_amount,
                verified_currency=verified_currency,
                recovered_at=func.now(),
                last_error=None,
                lease_expires_at=None,
                updated_at=func.now(),
            )
            .execution_options(synchronize_session=False)
        )

        if recovery_update.rowcount != 1:
            raise RuntimeError(
                "Recovery lease expired or was reclaimed before commit. "
                "The Trivia credit transaction must be rolled back."
            )

        logger.info(
            "Recovered Trivia payment %s; credited %s tries.",
            reference,
            tries,
        )

        return "recovered"

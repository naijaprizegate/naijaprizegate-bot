# ========================================
# services/payment_recovery.py
# ========================================


"""
Flutterwave individual payment recovery.

This module only discovers eligible local payment records and creates
recovery jobs. It does not verify transactions or credit customers.
"""

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


RECOVERY_SOURCE_QUERIES = {
    "payments": """
        INSERT INTO payment_recovery_jobs (
            local_payment_source,
            payment_reference,
            provider,
            recovery_status,
            next_attempt_at,
            created_at,
            updated_at
        )
        SELECT
            'payments',
            tx_ref,
            'flutterwave',
            CASE
                WHEN UPPER(TRIM(status)) = 'SUCCESSFUL'
                    THEN 'manual_review'
                ELSE 'pending'
            END,
            NOW(),
            NOW(),
            NOW()
        FROM payments
        WHERE LOWER(TRIM(payment_provider))
              IN ('flutterwave', 'flw')
          AND NULLIF(TRIM(tx_ref), '') IS NOT NULL
          AND credited_at IS NULL
          AND UPPER(TRIM(status))
              IN ('PENDING', 'EXPIRED', 'SUCCESSFUL')
          AND created_at <= NOW() - INTERVAL '30 minutes'
        ON CONFLICT (local_payment_source, payment_reference)
        DO NOTHING
        RETURNING id
    """,

    "jamb_payments": """
        INSERT INTO payment_recovery_jobs (
            local_payment_source,
            payment_reference,
            provider,
            recovery_status,
            next_attempt_at,
            created_at,
            updated_at
        )
        SELECT
            'jamb_payments',
            payment_reference,
            'flutterwave',
            CASE
                WHEN LOWER(TRIM(payment_status)) = 'successful'
                    THEN 'manual_review'
                ELSE 'pending'
            END,
            NOW(),
            NOW(),
            NOW()
        FROM jamb_payments
        WHERE LOWER(TRIM(COALESCE(provider, '')))
              IN ('flutterwave', 'flw')
          AND NULLIF(TRIM(payment_reference), '') IS NOT NULL
          AND credited_at IS NULL
          AND LOWER(TRIM(payment_status))
              IN ('pending', 'expired', 'successful')
          AND created_at <= NOW() - INTERVAL '30 minutes'
        ON CONFLICT (local_payment_source, payment_reference)
        DO NOTHING
        RETURNING id
    """,

    "mockjamb_payments": """
        INSERT INTO payment_recovery_jobs (
            local_payment_source,
            payment_reference,
            provider,
            recovery_status,
            next_attempt_at,
            created_at,
            updated_at
        )
        SELECT
            'mockjamb_payments',
            payment_reference,
            'flutterwave',
            CASE
                WHEN LOWER(TRIM(payment_status)) = 'successful'
                    THEN 'manual_review'
                ELSE 'pending'
            END,
            NOW(),
            NOW(),
            NOW()
        FROM mockjamb_payments
        WHERE LOWER(TRIM(COALESCE(provider, '')))
              IN ('flutterwave', 'flw')
          AND NULLIF(TRIM(payment_reference), '') IS NOT NULL
          AND credited_at IS NULL
          AND LOWER(TRIM(payment_status))
              IN ('pending', 'expired', 'successful')
          AND created_at <= NOW() - INTERVAL '30 minutes'
        ON CONFLICT (local_payment_source, payment_reference)
        DO NOTHING
        RETURNING id
    """,

    "mockwaec_payments": """
        INSERT INTO payment_recovery_jobs (
            local_payment_source,
            payment_reference,
            provider,
            recovery_status,
            next_attempt_at,
            created_at,
            updated_at
        )
        SELECT
            'mockwaec_payments',
            payment_reference,
            'flutterwave',
            CASE
                WHEN LOWER(TRIM(payment_status)) = 'successful'
                    THEN 'manual_review'
                ELSE 'pending'
            END,
            NOW(),
            NOW(),
            NOW()
        FROM mockwaec_payments
        WHERE LOWER(TRIM(COALESCE(provider, '')))
              IN ('flutterwave', 'flw')
          AND NULLIF(TRIM(payment_reference), '') IS NOT NULL
          AND credited_at IS NULL
          AND LOWER(TRIM(payment_status))
              IN ('pending', 'expired', 'successful')
          AND created_at <= NOW() - INTERVAL '30 minutes'
        ON CONFLICT (local_payment_source, payment_reference)
        DO NOTHING
        RETURNING id
    """,

    "waec_payments": """
        INSERT INTO payment_recovery_jobs (
            local_payment_source,
            payment_reference,
            provider,
            recovery_status,
            next_attempt_at,
            created_at,
            updated_at
        )
        SELECT
            'waec_payments',
            payment_reference,
            'flutterwave',
            CASE
                WHEN LOWER(TRIM(payment_status)) = 'successful'
                    THEN 'manual_review'
                ELSE 'pending'
            END,
            NOW(),
            NOW(),
            NOW()
        FROM waec_payments
        WHERE LOWER(TRIM(COALESCE(provider, '')))
              IN ('flutterwave', 'flw')
          AND NULLIF(TRIM(payment_reference), '') IS NOT NULL
          AND credited_at IS NULL
          AND LOWER(TRIM(payment_status))
              IN ('pending', 'expired', 'successful')
          AND created_at <= NOW() - INTERVAL '30 minutes'
        ON CONFLICT (local_payment_source, payment_reference)
        DO NOTHING
        RETURNING id
    """,

    "university_payments": """
        INSERT INTO payment_recovery_jobs (
            local_payment_source,
            payment_reference,
            provider,
            recovery_status,
            next_attempt_at,
            created_at,
            updated_at
        )
        SELECT
            'university_payments',
            payment_reference,
            'flutterwave',
            CASE
                WHEN LOWER(TRIM(payment_status)) = 'successful'
                    THEN 'manual_review'
                ELSE 'pending'
            END,
            NOW(),
            NOW(),
            NOW()
        FROM university_payments
        WHERE LOWER(TRIM(COALESCE(provider, '')))
              IN ('flutterwave', 'flw')
          AND NULLIF(TRIM(payment_reference), '') IS NOT NULL
          AND credited_at IS NULL
          AND LOWER(TRIM(payment_status))
              IN ('pending', 'expired', 'successful')
          AND created_at <= NOW() - INTERVAL '30 minutes'
        ON CONFLICT (local_payment_source, payment_reference)
        DO NOTHING
        RETURNING id
    """,
}


async def enqueue_eligible_payment_recoveries(
    session: AsyncSession,
) -> dict[str, int]:
    """
    Discover eligible Flutterwave payment records and create recovery jobs.

    Existing jobs are preserved. No payment records or user balances
    are modified.

    Successful-but-uncredited records are initially marked manual_review
    pending product-specific idempotency checks.
    """

    inserted_counts: dict[str, int] = {}

    try:
        for source, query in RECOVERY_SOURCE_QUERIES.items():
            result = await session.execute(text(query))

            inserted_counts[source] = len(result.fetchall())

        await session.commit()

        return inserted_counts

    except Exception:
        await session.rollback()
        raise

async def claim_payment_recovery_jobs(
    session: AsyncSession,
    batch_size: int = 10,
    lease_seconds: int = 300,
) -> list[dict]:
    """
    Atomically claim due payment recovery jobs.

    Claims pending/retry jobs whose next_attempt_at is due,
    and processing jobs whose previous lease has expired.

    The claim is committed before the jobs are returned.
    This allows the worker to contact Flutterwave only after
    it owns the recovery-job lease.
    """

    if batch_size < 1:
        raise ValueError("batch_size must be at least 1")

    if lease_seconds < 1:
        raise ValueError("lease_seconds must be at least 1")

    claim_sql = text("""
        WITH jobs_to_claim AS (
            SELECT id
            FROM payment_recovery_jobs
            WHERE
                (
                    recovery_status IN ('pending', 'retry')
                    AND next_attempt_at <= NOW()
                )
                OR
                (
                    recovery_status = 'processing'
                    AND lease_expires_at IS NOT NULL
                    AND lease_expires_at <= NOW()
                )
            ORDER BY
                CASE
                    WHEN recovery_status = 'processing'
                        THEN lease_expires_at
                    ELSE next_attempt_at
                END ASC,
                created_at ASC
            LIMIT :batch_size
            FOR UPDATE SKIP LOCKED
        )
        UPDATE payment_recovery_jobs AS job
        SET
            recovery_status = 'processing',
            attempt_count = job.attempt_count + 1,
            last_attempt_at = NOW(),
            lease_expires_at =
                NOW() + (:lease_seconds * INTERVAL '1 second'),
            updated_at = NOW()
        FROM jobs_to_claim
        WHERE job.id = jobs_to_claim.id
        RETURNING
            job.id,
            job.local_payment_source,
            job.payment_reference,
            job.provider,
            job.recovery_status,
            job.attempt_count,
            job.lease_expires_at,
            job.provider_transaction_id,
            job.verified_amount,
            job.verified_currency
    """)

    try:
        result = await session.execute(
            claim_sql,
            {
                "batch_size": batch_size,
                "lease_seconds": lease_seconds,
            },
        )

        claimed_jobs = [
            dict(row._mapping)
            for row in result.fetchall()
        ]

        # Commit ownership before any external payment verification.
        await session.commit()

        return claimed_jobs

    except Exception:
        await session.rollback()
        raise
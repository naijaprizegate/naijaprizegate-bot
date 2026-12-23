"""
Add provider/currency fields to product payment tables
and create the payment_recovery_jobs table.

Historical payment records are not backfilled.
Existing provider and currency values are preserved.
"""

import json
import os
from datetime import datetime, timezone

import psycopg2


MIGRATION_NAME = "add_payment_recovery_v1"


def main():
    database_url = os.environ.get("DATABASE_URL")

    if not database_url:
        raise RuntimeError(
            "DATABASE_URL not found in environment."
        )

    # psycopg2 requires a synchronous PostgreSQL URL.
    if database_url.startswith("postgresql+asyncpg://"):
        database_url = database_url.replace(
            "postgresql+asyncpg://",
            "postgresql://",
            1,
        )

    conn = None
    cur = None

    try:
        conn = psycopg2.connect(database_url)
        cur = conn.cursor()

        # Ensure migration tracking exists.
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS public.schema_migrations (
                name TEXT PRIMARY KEY,
                applied_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
                meta JSONB DEFAULT '{}'::jsonb
            );
            """
        )

        # Stop if this migration has already been recorded.
        cur.execute(
            """
            SELECT 1
            FROM public.schema_migrations
            WHERE name = %s
            LIMIT 1;
            """,
            (MIGRATION_NAME,),
        )

        if cur.fetchone():
            print(
                f"Migration already applied: {MIGRATION_NAME}"
            )
            conn.commit()
            return

        print(f"Starting migration: {MIGRATION_NAME}")

        # --------------------------------------------------
        # 1. Add provider/currency fields.
        #
        # Existing records are deliberately NOT backfilled.
        # Existing columns are preserved.
        # --------------------------------------------------

        schema_changes = [
            """
            ALTER TABLE public.jamb_payments
            ADD COLUMN IF NOT EXISTS currency TEXT;
            """,
            """
            ALTER TABLE public.mockjamb_payments
            ADD COLUMN IF NOT EXISTS provider TEXT;
            """,
            """
            ALTER TABLE public.mockjamb_payments
            ADD COLUMN IF NOT EXISTS currency TEXT;
            """,
            """
            ALTER TABLE public.mockwaec_payments
            ADD COLUMN IF NOT EXISTS provider TEXT;
            """,
            """
            ALTER TABLE public.mockwaec_payments
            ADD COLUMN IF NOT EXISTS currency TEXT;
            """,
            """
            ALTER TABLE public.waec_payments
            ADD COLUMN IF NOT EXISTS provider TEXT;
            """,
            """
            ALTER TABLE public.waec_payments
            ADD COLUMN IF NOT EXISTS currency TEXT;
            """,
            """
            ALTER TABLE public.university_payments
            ADD COLUMN IF NOT EXISTS currency TEXT;
            """,
        ]

        for statement in schema_changes:
            cur.execute(statement)

        # --------------------------------------------------
        # 2. Create recovery tracking table.
        #
        # This table deliberately has no foreign key because
        # payments originate from six different tables.
        # Their primary-key types are not identical.
        # --------------------------------------------------

        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS public.payment_recovery_jobs (
                id UUID PRIMARY KEY DEFAULT gen_random_uuid(),

                local_payment_source TEXT NOT NULL,
                payment_reference TEXT NOT NULL,

                provider TEXT NOT NULL,

                recovery_status TEXT NOT NULL DEFAULT 'pending',

                attempt_count INTEGER NOT NULL DEFAULT 0,

                next_attempt_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                last_attempt_at TIMESTAMPTZ,
                lease_expires_at TIMESTAMPTZ,

                provider_transaction_id TEXT,

                verified_amount NUMERIC(18, 2),
                verified_currency TEXT,

                last_error TEXT,

                recovered_at TIMESTAMPTZ,

                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),

                CONSTRAINT uq_payment_recovery_source_reference
                    UNIQUE (
                        local_payment_source,
                        payment_reference
                    ),

                CONSTRAINT chk_payment_recovery_attempt_count
                    CHECK (attempt_count >= 0),

                CONSTRAINT chk_payment_recovery_status
                    CHECK (
                        recovery_status IN (
                            'pending',
                            'processing',
                            'retry',
                            'recovered',
                            'manual_review',
                            'not_recoverable'
                        )
                    )
            );
            """
        )

        # --------------------------------------------------
        # 3. Add indexes for safe and efficient job processing.
        # --------------------------------------------------

        cur.execute(
            """
            CREATE INDEX IF NOT EXISTS
                idx_payment_recovery_jobs_due
            ON public.payment_recovery_jobs (
                next_attempt_at,
                created_at
            )
            WHERE recovery_status IN ('pending', 'retry');
            """
        )

        cur.execute(
            """
            CREATE INDEX IF NOT EXISTS
                idx_payment_recovery_jobs_expired_lease
            ON public.payment_recovery_jobs (
                lease_expires_at
            )
            WHERE recovery_status = 'processing';
            """
        )

        cur.execute(
            """
            CREATE UNIQUE INDEX IF NOT EXISTS
                uq_payment_recovery_provider_transaction
            ON public.payment_recovery_jobs (
                provider,
                provider_transaction_id
            )
            WHERE provider_transaction_id IS NOT NULL;
            """
        )

        # --------------------------------------------------
        # 4. Record the migration.
        # --------------------------------------------------

        cur.execute(
            """
            INSERT INTO public.schema_migrations (name, meta)
            VALUES (%s, %s::jsonb);
            """,
            (
                MIGRATION_NAME,
                json.dumps(
                    {
                        "applied_by": "render_migration_script",
                        "applied_at": datetime.now(
                            timezone.utc
                        ).isoformat(),
                        "notes": (
                            "Added provider/currency columns "
                            "and payment recovery tracking. "
                            "Historical payments were not "
                            "backfilled."
                        ),
                    }
                ),
            ),
        )

        conn.commit()

        print("Migration applied successfully.")
        print("Payment provider/currency columns verified.")
        print("Created or verified table: payment_recovery_jobs")
        print("Created or verified payment recovery indexes.")

    except Exception as exc:
        if conn is not None:
            conn.rollback()

        print("Migration failed; transaction rolled back.")
        print("Error:", exc)
        raise

    finally:
        if cur is not None:
            cur.close()

        if conn is not None:
            conn.close()


if __name__ == "__main__":
    main()
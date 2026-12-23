BEGIN;

-- =========================================================
-- 1. Ensure migration tracking exists
-- =========================================================

CREATE TABLE IF NOT EXISTS public.schema_migrations (
    name TEXT PRIMARY KEY,
    applied_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
    meta JSONB DEFAULT '{}'::jsonb
);

-- =========================================================
-- 2. Add missing payment provider and currency columns
--
-- All new columns are nullable.
-- Existing records are NOT backfilled.
-- =========================================================

ALTER TABLE public.jamb_payments
ADD COLUMN IF NOT EXISTS currency TEXT;

ALTER TABLE public.mockjamb_payments
ADD COLUMN IF NOT EXISTS provider TEXT;

ALTER TABLE public.mockjamb_payments
ADD COLUMN IF NOT EXISTS currency TEXT;

ALTER TABLE public.mockwaec_payments
ADD COLUMN IF NOT EXISTS provider TEXT;

ALTER TABLE public.mockwaec_payments
ADD COLUMN IF NOT EXISTS currency TEXT;

ALTER TABLE public.waec_payments
ADD COLUMN IF NOT EXISTS provider TEXT;

ALTER TABLE public.waec_payments
ADD COLUMN IF NOT EXISTS currency TEXT;

ALTER TABLE public.university_payments
ADD COLUMN IF NOT EXISTS currency TEXT;

-- =========================================================
-- 3. Create payment recovery tracking table
-- =========================================================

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

-- =========================================================
-- 4. Create recovery processing indexes
-- =========================================================

CREATE INDEX IF NOT EXISTS
    idx_payment_recovery_jobs_due
ON public.payment_recovery_jobs (
    next_attempt_at,
    created_at
)
WHERE recovery_status IN ('pending', 'retry');

CREATE INDEX IF NOT EXISTS
    idx_payment_recovery_jobs_expired_lease
ON public.payment_recovery_jobs (
    lease_expires_at
)
WHERE recovery_status = 'processing';

CREATE UNIQUE INDEX IF NOT EXISTS
    uq_payment_recovery_provider_transaction
ON public.payment_recovery_jobs (
    provider,
    provider_transaction_id
)
WHERE provider_transaction_id IS NOT NULL;

-- =========================================================
-- 5. Record successful migration
-- =========================================================

INSERT INTO public.schema_migrations (name, meta)
VALUES (
    'add_payment_recovery_v1',
    jsonb_build_object(
        'applied_by', 'supabase_sql_editor',
        'applied_at', NOW(),
        'notes',
        'Added payment provider/currency fields and payment recovery tracking. Historical payments were not backfilled.'
    )
)
ON CONFLICT (name) DO NOTHING;

COMMIT;
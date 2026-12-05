# ====================================================
# services/waec_payments.py
# ==================================================
from sqlalchemy import text


async def create_pending_waec_payment(
    session,
    payment_reference: str,
    user_id: int,
    amount_paid: int,
    question_credits_added: int = 0,
    mock_sessions_added: int = 0,
    subject_code: str | None = None,
    topic_id: str | None = None,
    provider: str | None = None,
    currency: str | None = None,
):
    await session.execute(
        text("""
                insert into waec_payments (
                payment_reference,
                user_id,
                amount_paid,
                provider,
                currency,
                question_credits_added,
                mock_sessions_added,
                subject_code,
                topic_id,
                payment_status
            )
            values (
                :payment_reference,
                :user_id,
                :amount_paid,
                :provider,
                :currency,
                :question_credits_added,
                :mock_sessions_added,
                :subject_code,
                :topic_id,
                'pending'
            )
        """),
        {
            "payment_reference": payment_reference,
            "user_id": int(user_id),
            "amount_paid": int(amount_paid),
            "provider": provider,
            "currency": currency,
            "question_credits_added": int(question_credits_added),
            "mock_sessions_added": int(mock_sessions_added),
            "subject_code": subject_code,
            "topic_id": topic_id,
        },
    )

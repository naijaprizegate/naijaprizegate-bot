# ====================================================
# handlers/waecpractice.py
# ===================================================
import json
import math
import logging
from datetime import datetime, timedelta, timezone
from typing import Optional

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import CommandHandler, CallbackQueryHandler, ContextTypes
from sqlalchemy import text
from helpers import md_escape

from services.flutterwave_client import create_checkout, build_tx_ref, calculate_waec_credits
from services.waec_payments import create_pending_waec_payment
from db import get_async_session
from waec_loader import (
    get_waec_subjects,
    get_waec_subject_by_code,
    get_waec_subject_topics,
    prepare_waec_topic_question_batch,
    prepare_waec_subject_question_batch,
    prepare_waec_english_objective_batch,
)

logger = logging.getLogger(__name__)

TOPICS_PER_PAGE = 7


def get_waec_grade_from_score(score: int) -> str:
    score = int(score or 0)

    if score >= 75:
        return "A1"
    if score >= 70:
        return "B2"
    if score >= 65:
        return "B3"
    if score >= 60:
        return "C4"
    if score >= 55:
        return "C5"
    if score >= 50:
        return "C6"
    if score >= 45:
        return "D7"
    if score >= 40:
        return "E8"
    return "F9"


def calculate_waec_score_over_100(correct_count: int, total_questions: int) -> int:
    correct_count = int(correct_count or 0)
    total_questions = int(total_questions or 0)

    if total_questions <= 0:
        return 0

    return round((correct_count / total_questions) * 100)

# =============================
# DB helpers
# =============================
async def ensure_waec_user_access(user_id: int):
    async with get_async_session() as session:
        async with session.begin():
            await session.execute(
                text("""
                    insert into waec_user_access (user_id)
                    values (:user_id)
                    on conflict (user_id) do nothing
                """),
                {"user_id": user_id},
            )


async def get_waec_user_access(user_id: int) -> Optional[dict]:
    async with get_async_session() as session:
        result = await session.execute(
            text("""
                select
                    free_questions_remaining,
                    paid_question_credits,
                    mock_sessions_available,
                    total_questions_used
                from waec_user_access
                where user_id = :user_id
            """),
            {"user_id": user_id},
        )
        row = result.mappings().first()
        return dict(row) if row else None

async def create_waec_session(
    user_id: int,
    subject_code: str,
    topic_id: str,
    question_target: int,
    mode: str = "topic_practice",
) -> int:
    async with get_async_session() as session:
        async with session.begin():
            result = await session.execute(
                text("""
                    insert into waec_sessions (
                        user_id,
                        subject_code,
                        topic_id,
                        mode,
                        question_target,
                        status
                    )
                    values (
                        :user_id,
                        :subject_code,
                        :topic_id,
                        :mode,
                        :question_target,
                        'active'
                    )
                    returning id
                """),
                {
                    "user_id": user_id,
                    "subject_code": subject_code,
                    "topic_id": topic_id,
                    "mode": mode,
                    "question_target": question_target,
                },
            )
            session_id = result.scalar_one()
            return int(session_id)


async def get_seen_question_ids_for_topic(user_id: int, subject_code: str, topic_id: str) -> list[str]:
    async with get_async_session() as session:
        result = await session.execute(
            text("""
                select question_id
                from waec_user_topic_history
                where user_id = :user_id
                  and subject_code = :subject_code
                  and topic_id = :topic_id
            """),
            {
                "user_id": user_id,
                "subject_code": subject_code,
                "topic_id": topic_id,
            },
        )
        rows = result.fetchall()
        return [str(row[0]) for row in rows]


async def reset_topic_history(user_id: int, subject_code: str, topic_id: str):
    async with get_async_session() as session:
        async with session.begin():
            await session.execute(
                text("""
                    delete from waec_user_topic_history
                    where user_id = :user_id
                      and subject_code = :subject_code
                      and topic_id = :topic_id
                """),
                {
                    "user_id": user_id,
                    "subject_code": subject_code,
                    "topic_id": topic_id,
                },
            )


async def get_waec_paid_question_credits(user_id: int) -> int:
    access = await get_waec_user_access(user_id)
    return int((access or {}).get("paid_question_credits", 0))

async def get_waec_mock_sessions_available(user_id: int) -> int:
    access = await get_waec_user_access(user_id)
    return int((access or {}).get("mock_sessions_available", 0))


async def deduct_one_waec_mock_session(user_id: int) -> bool:
    """
    Deduct 1 mock session if available.
    Returns True if deducted, False otherwise.
    """
    async with get_async_session() as session:
        async with session.begin():
            result = await session.execute(
                text("""
                    update waec_user_access
                    set
                        mock_sessions_available = mock_sessions_available - 1,
                        updated_at = now()
                    where user_id = :user_id
                      and mock_sessions_available > 0
                    returning mock_sessions_available
                """),
                {"user_id": user_id},
            )
            row = result.first()
            return row is not None


async def deduct_one_free_question(user_id: int) -> bool:
    """
    Deduct 1 free question if available.
    Returns True if deducted, False otherwise.
    """
    async with get_async_session() as session:
        async with session.begin():
            result = await session.execute(
                text("""
                    update waec_user_access
                    set
                        free_questions_remaining = free_questions_remaining - 1,
                        total_questions_used = total_questions_used + 1,
                        updated_at = now()
                    where user_id = :user_id
                      and free_questions_remaining > 0
                    returning free_questions_remaining
                """),
                {"user_id": user_id},
            )
            row = result.first()
            return row is not None


async def deduct_one_paid_question(user_id: int) -> bool:
    """
    Deduct 1 paid question credit if available.
    Returns True if deducted, False otherwise.
    """
    async with get_async_session() as session:
        async with session.begin():
            result = await session.execute(
                text("""
                    update waec_user_access
                    set
                        paid_question_credits = paid_question_credits - 1,
                        total_questions_used = total_questions_used + 1,
                        updated_at = now()
                    where user_id = :user_id
                      and paid_question_credits > 0
                    returning paid_question_credits
                """),
                {"user_id": user_id},
            )
            row = result.first()
            return row is not None


async def add_question_to_topic_history(
    user_id: int,
    subject_code: str,
    topic_id: str,
    question_id: str,
):
    async with get_async_session() as session:
        async with session.begin():
            await session.execute(
                text("""
                    insert into waec_user_topic_history (
                        user_id,
                        subject_code,
                        topic_id,
                        question_id
                    )
                    values (
                        :user_id,
                        :subject_code,
                        :topic_id,
                        :question_id
                    )
                    on conflict (user_id, subject_code, topic_id, question_id) do nothing
                """),
                {
                    "user_id": user_id,
                    "subject_code": subject_code,
                    "topic_id": topic_id,
                    "question_id": question_id,
                },
            )


async def record_waec_attempt(
    session_id: int,
    user_id: int,
    subject_code: str,
    topic_id: str,
    question_id: str,
    selected_option: str,
    correct_option: str,
    is_correct: bool,
):
    async with get_async_session() as session:
        async with session.begin():
            await session.execute(
                text("""
                    insert into waec_attempts (
                        session_id,
                        user_id,
                        subject_code,
                        topic_id,
                        question_id,
                        selected_option,
                        correct_option,
                        is_correct
                    )
                    values (
                        :session_id,
                        :user_id,
                        :subject_code,
                        :topic_id,
                        :question_id,
                        :selected_option,
                        :correct_option,
                        :is_correct
                    )
                """),
                {
                    "session_id": session_id,
                    "user_id": user_id,
                    "subject_code": subject_code,
                    "topic_id": topic_id,
                    "question_id": question_id,
                    "selected_option": selected_option,
                    "correct_option": correct_option,
                    "is_correct": is_correct,
                },
            )


async def increment_waec_session_served(session_id: int):
    async with get_async_session() as session:
        async with session.begin():
            await session.execute(
                text("""
                    update waec_sessions
                    set
                        questions_served = questions_served + 1
                    where id = :session_id
                """),
                {"session_id": session_id},
            )


async def increment_waec_session_result(session_id: int, is_correct: bool):
    async with get_async_session() as session:
        async with session.begin():
            if is_correct:
                await session.execute(
                    text("""
                        update waec_sessions
                        set
                            correct_count = correct_count + 1
                        where id = :session_id
                    """),
                    {"session_id": session_id},
                )
            else:
                await session.execute(
                    text("""
                        update waec_sessions
                        set
                            wrong_count = wrong_count + 1
                        where id = :session_id
                    """),
                    {"session_id": session_id},
                )


async def complete_waec_session(session_id: int):
    async with get_async_session() as session:
        async with session.begin():
            await session.execute(
                text("""
                    update waec_sessions
                    set
                        status = 'completed',
                        ended_at = now()
                    where id = :session_id
                """),
                {"session_id": session_id},
            )


async def clear_waec_session_state(context: ContextTypes.DEFAULT_TYPE):
    keys_to_clear = [
        "wp_session_id",
        "wp_session_mode",
        "wp_question_batch",
        "wp_question_ids",
        "wp_current_index",
        "wp_first_question_started",
        "wp_session_target",
        "wp_correct_count",
        "wp_wrong_count",
        "wp_current_question",
        "wp_answered_current",
        "wp_served_question_ids",
        "wp_shown_passages",
        "wp_last_passage",
        "wp_last_passage_id_shown",
        "wp_active_passage_message_id",
        "wp_last_selected_option",
        "wp_last_correct_option",
        "wp_last_answered_question",
        "wp_last_answered_question_order",
        "wp_wrong_questions",
        "wp_details_opened",
        "wp_review_index",
        "wp_review_question",
        "wp_review_details_opened",
    ]

    for key in keys_to_clear:
        context.user_data.pop(key, None)


# =============================
# Mock-by-subject helpers
# =============================
def get_waec_mock_question_count(subject_code: str) -> int:
    subject_code = str(subject_code or "").strip().lower()
    return 60 if subject_code == "eng" else 40


def get_waec_mock_duration_minutes(subject_code: str) -> int:
    subject_code = str(subject_code or "").strip().lower()
    return 45 if subject_code == "eng" else 30


def extract_correct_option(question: dict) -> str:
    for key in ("correct_option", "correct_answer", "answer", "correctAnswer"):
        value = question.get(key)
        if value:
            return str(value).strip().upper()
    return ""


def format_waec_mock_time_remaining(exam_ends_at) -> str:
    if not exam_ends_at:
        return "Unknown"

    if isinstance(exam_ends_at, str):
        try:
            exam_ends_at = datetime.fromisoformat(exam_ends_at.replace("Z", "+00:00"))
        except Exception:
            return "Unknown"

    if exam_ends_at.tzinfo is None:
        exam_ends_at = exam_ends_at.replace(tzinfo=timezone.utc)

    now = datetime.now(timezone.utc)
    delta = exam_ends_at - now
    total_seconds = int(delta.total_seconds())

    if total_seconds <= 0:
        return "Time up"

    hours = total_seconds // 3600
    minutes = (total_seconds % 3600) // 60

    if hours > 0:
        return f"{hours}h {minutes}m"

    return f"{minutes}m"


def is_waec_mock_time_expired(exam_ends_at) -> bool:
    if not exam_ends_at:
        return False

    if isinstance(exam_ends_at, str):
        try:
            exam_ends_at = datetime.fromisoformat(exam_ends_at.replace("Z", "+00:00"))
        except Exception:
            return False

    if exam_ends_at.tzinfo is None:
        exam_ends_at = exam_ends_at.replace(tzinfo=timezone.utc)

    return datetime.now(timezone.utc) >= exam_ends_at


async def get_seen_question_ids_for_subject(user_id: int, subject_code: str) -> list[str]:
    async with get_async_session() as session:
        result = await session.execute(
            text("""
                select distinct question_id
                from waec_user_topic_history
                where user_id = :user_id
                  and subject_code = :subject_code
            """),
            {
                "user_id": user_id,
                "subject_code": subject_code,
            },
        )
        rows = result.fetchall()
        return [str(row[0]) for row in rows]


async def reset_subject_history(user_id: int, subject_code: str):
    async with get_async_session() as session:
        async with session.begin():
            await session.execute(
                text("""
                    delete from waec_user_topic_history
                    where user_id = :user_id
                      and subject_code = :subject_code
                """),
                {
                    "user_id": user_id,
                    "subject_code": subject_code,
                },
            )


async def add_question_to_subject_history(
    user_id: int,
    subject_code: str,
    question_id: str,
    topic_id: str | None = None,
):
    async with get_async_session() as session:
        async with session.begin():
            await session.execute(
                text("""
                    insert into waec_user_topic_history (
                        user_id,
                        subject_code,
                        topic_id,
                        question_id
                    )
                    values (
                        :user_id,
                        :subject_code,
                        :topic_id,
                        :question_id
                    )
                    on conflict (user_id, subject_code, topic_id, question_id) do nothing
                """),
                {
                    "user_id": user_id,
                    "subject_code": subject_code,
                    "topic_id": topic_id or "__mock_subject__",
                    "question_id": question_id,
                },
            )


async def deduct_paid_questions(user_id: int, question_count: int) -> bool:
    async with get_async_session() as session:
        async with session.begin():
            result = await session.execute(
                text("""
                    update waec_user_access
                    set
                        paid_question_credits = paid_question_credits - :question_count,
                        total_questions_used = total_questions_used + :question_count,
                        updated_at = now()
                    where user_id = :user_id
                      and paid_question_credits >= :question_count
                    returning paid_question_credits
                """),
                {
                    "user_id": user_id,
                    "question_count": int(question_count),
                },
            )
            row = result.first()
            return row is not None


async def get_latest_active_waec_mock_session_for_user(user_id: int, subject_code: str) -> Optional[dict]:
    async with get_async_session() as session:
        result = await session.execute(
            text("""
                select
                    id,
                    user_id,
                    subject_code,
                    topic_id,
                    mode,
                    question_target,
                    questions_served,
                    correct_count,
                    wrong_count,
                    current_question_index,
                    exam_ends_at,
                    status,
                    created_at,
                    ended_at,
                    updated_at
                from waec_sessions
                where user_id = :user_id
                  and subject_code = :subject_code
                  and mode = 'mock_waec'
                  and status = 'active'
                order by id desc
                limit 1
            """),
            {
                "user_id": int(user_id),
                "subject_code": subject_code,
            },
        )
        row = result.mappings().first()
        return dict(row) if row else None


async def set_waec_session_current_question_index(session_id: int, current_question_index: int):
    async with get_async_session() as session:
        async with session.begin():
            await session.execute(
                text("""
                    update waec_sessions
                    set
                        current_question_index = :current_question_index,
                        updated_at = now()
                    where id = :session_id
                """),
                {
                    "session_id": int(session_id),
                    "current_question_index": int(current_question_index),
                },
            )


async def get_waec_session_paper(session_id: int) -> list[dict]:
    async with get_async_session() as session:
        result = await session.execute(
            text("""
                select
                    id,
                    session_id,
                    user_id,
                    subject_code,
                    question_id,
                    question_order,
                    question_json,
                    correct_option,
                    selected_option,
                    is_correct,
                    created_at,
                    updated_at
                from waec_session_questions
                where session_id = :session_id
                order by question_order asc
            """),
            {"session_id": int(session_id)},
        )
        rows = result.mappings().all()
        return [dict(row) for row in rows]


async def create_waec_subject_mock_paper_if_needed(
    user_id: int,
    session_id: int,
    subject_code: str,
) -> dict:
    existing_paper = await get_waec_session_paper(session_id)
    if existing_paper:
        return {
            "created_now": False,
            "paper_rows": existing_paper,
            "selected_count": len(existing_paper),
            "cycle_reset": False,
        }

    seen_question_ids = await get_seen_question_ids_for_subject(user_id, subject_code)
    requested_count = get_waec_mock_question_count(subject_code)

    if subject_code == "eng":
        batch = prepare_waec_english_objective_batch(
            seen_question_ids=seen_question_ids,
        )
    else:
        batch = prepare_waec_subject_question_batch(
            subject_code=subject_code,
            requested_count=requested_count,
            seen_question_ids=seen_question_ids,
        )

    if batch.get("cycle_reset"):
        await reset_subject_history(user_id, subject_code)

    selected_questions = batch["selected_questions"]

    async with get_async_session() as session:
        async with session.begin():
            for idx, question in enumerate(selected_questions, start=1):
                await session.execute(
                    text("""
                        insert into waec_session_questions (
                            session_id,
                            user_id,
                            subject_code,
                            question_id,
                            question_order,
                            question_json,
                            correct_option,
                            selected_option,
                            is_correct,
                            created_at,
                            updated_at
                        )
                        values (
                            :session_id,
                            :user_id,
                            :subject_code,
                            :question_id,
                            :question_order,
                            :question_json,
                            :correct_option,
                            null,
                            null,
                            now(),
                            now()
                        )
                        on conflict (session_id, question_id) do nothing
                    """),
                    {
                        "session_id": int(session_id),
                        "user_id": int(user_id),
                        "subject_code": subject_code,
                        "question_id": str(question.get("id")),
                        "question_order": idx,
                        "question_json": json.dumps(question),
                        "correct_option": extract_correct_option(question),
                    },
                )

    for question in selected_questions:
        await add_question_to_subject_history(
            user_id=user_id,
            subject_code=subject_code,
            question_id=str(question.get("id")),
            topic_id=str(question.get("topic_id") or "__mock_subject__"),
        )

    paper_rows = await get_waec_session_paper(session_id)

    return {
        "created_now": True,
        "paper_rows": paper_rows,
        "selected_count": len(paper_rows),
        "cycle_reset": bool(batch.get("cycle_reset")),
    }


async def create_waec_mock_session(
    user_id: int,
    subject_code: str,
    question_target: int,
) -> int:
    exam_ends_at = datetime.now(timezone.utc) + timedelta(
        minutes=get_waec_mock_duration_minutes(subject_code)
    )

    async with get_async_session() as session:
        async with session.begin():
            result = await session.execute(
                text("""
                    insert into waec_sessions (
                        user_id,
                        subject_code,
                        topic_id,
                        mode,
                        question_target,
                        current_question_index,
                        exam_ends_at,
                        status,
                        updated_at
                    )
                    values (
                        :user_id,
                        :subject_code,
                        :topic_id,
                        'mock_waec',
                        :question_target,
                        0,
                        :exam_ends_at,
                        'active',
                        now()
                    )
                    returning id
                """),
                {
                    "user_id": int(user_id),
                    "subject_code": subject_code,
                    "topic_id": "__mock_subject__",
                    "question_target": int(question_target),
                    "exam_ends_at": exam_ends_at,
                },
            )
            session_id = result.scalar_one()
            return int(session_id)


async def get_waec_session_by_id(session_id: int) -> Optional[dict]:
    async with get_async_session() as session:
        result = await session.execute(
            text("""
                select
                    id,
                    user_id,
                    subject_code,
                    topic_id,
                    mode,
                    question_target,
                    questions_served,
                    correct_count,
                    wrong_count,
                    current_question_index,
                    exam_ends_at,
                    status,
                    created_at,
                    ended_at,
                    updated_at
                from waec_sessions
                where id = :session_id
                limit 1
            """),
            {"session_id": int(session_id)},
        )
        row = result.mappings().first()
        return dict(row) if row else None


def build_waec_mock_resume_text(subject_name: str, next_question_no: int, exam_ends_at) -> str:
    safe_subject_name = md_escape(str(subject_name))
    safe_next_question_no = md_escape(str(next_question_no))
    safe_remaining = md_escape(format_waec_mock_time_remaining(exam_ends_at))

    return (
        f"📝 *Resume Mock waec*\n\n"
        f"📘 Subject: *{safe_subject_name}*\n"
        f"⏱ Time Remaining: *{safe_remaining}*\n"
        f"➡ Resume From: *Question {safe_next_question_no}*\n\n"
        "Tap below to continue your subject mock\\."
    )


def make_waec_mock_resume_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("▶ Resume Mock", callback_data="wp_mock_resume")],
            [InlineKeyboardButton("🏠 Back to Main Menu", callback_data="menu:main")],
        ]
    )


def build_waec_mock_access_text(subject_name: str, question_count: int, mock_sessions_available: int) -> str:
    safe_subject_name = md_escape(str(subject_name))
    safe_question_count = md_escape(str(question_count))
    safe_mock_sessions = md_escape(str(mock_sessions_available))
    duration_text = "45 minutes" if question_count == 60 else "30 minutes"
    safe_duration = md_escape(duration_text)

    return (
        "📝 *Mock WAEC / NECO \\(By Subject\\)*\n\n"
        "This is a *full subject mock exam*\\.\n\n"
        f"📘 Subject: *{safe_subject_name}*\n"
        f"📚 Total Questions: *{safe_question_count}*\n"
        f"⏱ Time Allowed: *{safe_duration}*\n"
        f"🎟 Mock Sessions Available: *{safe_mock_sessions}*\n\n"
        "*What this means:*\n"
        "• You will answer a *full paper* for this subject\n"
        "• *Use of English* has *60 questions*\n"
        "• *Other subjects* have *40 questions*\n\n"
        "• If you want to practise only one topic, use *By Topics*\n"
        "• If you want to write the full subject like an exam, use *Mock WAEC / NECO \\(By Subject\\)*\n\n"
        "*Before you start:*\n"
        "• If you already have at least *1 mock session*, you can start now\n"
        "• If your mock sessions are *0*, get a mock session first\n\n"
        "Choose what you want to do below\\."
    )


def make_waec_mock_access_keyboard(subject_code: str, can_start: bool) -> InlineKeyboardMarkup:
    rows = []

    if can_start:
        rows.append([InlineKeyboardButton("▶ Start Mock Now", callback_data="wp_mock_start_paid")])

    rows.extend([
        [InlineKeyboardButton("🎟 Get 1 Mock Session — ₦100", callback_data="wp_mock_buy_1")],
        [InlineKeyboardButton("🎟 Get 2 Mock Sessions — ₦200", callback_data="wp_mock_buy_2")],
        [InlineKeyboardButton("🎟 Get 3 Mock Sessions — ₦300", callback_data="wp_mock_buy_3")],
        [InlineKeyboardButton("🎟 Get 4 Mock Sessions — ₦400", callback_data="wp_mock_buy_4")],
        [InlineKeyboardButton("🎟 Get 5 Mock Sessions — ₦500", callback_data="wp_mock_buy_5")],
        [InlineKeyboardButton("⬅️ Back to Mode", callback_data=f"wp_back_mode_{subject_code}")],
        [InlineKeyboardButton("🏠 Back to Main Menu", callback_data="menu:main")],
    ])

    return InlineKeyboardMarkup(rows)


def build_waec_batch_from_paper_rows(paper_rows: list[dict]) -> list[dict]:
    batch = []

    for row in paper_rows:
        payload = row.get("question_json")

        if isinstance(payload, str):
            try:
                payload = json.loads(payload)
            except Exception:
                payload = {}
        elif not isinstance(payload, dict):
            payload = {}

        batch.append(payload)

    return batch

# ------------------------------------
# Send Long Markdown Message
# -----------------------------------
async def send_long_markdown_message(
    message,
    text,
    reply_markup=None,
):
    MAX_LENGTH = 3500

    chunks = []

    while len(text) > MAX_LENGTH:

        split_at = text.rfind(
            "\n",
            0,
            MAX_LENGTH,
        )

        if split_at == -1:
            split_at = MAX_LENGTH

        chunks.append(
            text[:split_at]
        )

        text = text[split_at:]

    chunks.append(text)

    for index, chunk in enumerate(chunks):

        await message.reply_text(
            chunk,
            parse_mode="MarkdownV2",
            reply_markup=(
                reply_markup
                if index == len(chunks) - 1
                else None
            ),
        )


# =============================
# Keyboards
# =============================
def make_waec_subject_keyboard():
    subjects = get_waec_subjects()
    rows = []
    row = []

    for subject in subjects:
        row.append(
            InlineKeyboardButton(
                subject["name"],
                callback_data=f"wp_subj_{subject['code']}"
            )
        )
        if len(row) == 2:
            rows.append(row)
            row = []

    if row:
        rows.append(row)

    rows.append([InlineKeyboardButton("🏠 Back to Main Menu", callback_data="menu:main")])
    return InlineKeyboardMarkup(rows)


def make_waec_mode_keyboard(subject_code: str):
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("📚 By Topics", callback_data=f"wp_mode_topics_{subject_code}")],
            [InlineKeyboardButton("📝 Mock WAEC / NECO (By Subject)", callback_data=f"wp_mode_mock_{subject_code}")],
            [InlineKeyboardButton("⬅️ Back to Subjects", callback_data="waecpractice")],
            [InlineKeyboardButton("🏠 Back to Main Menu", callback_data="menu:main")],
        ]
    )


def make_topics_keyboard(subject_code: str, page: int = 1):
    topics = get_waec_subject_topics(subject_code)
    total_topics = len(topics)
    total_pages = max(1, math.ceil(total_topics / TOPICS_PER_PAGE))

    page = max(1, min(page, total_pages))

    start = (page - 1) * TOPICS_PER_PAGE
    end = start + TOPICS_PER_PAGE
    page_topics = topics[start:end]

    rows = []

    for topic in page_topics:
        rows.append([
            InlineKeyboardButton(
                f"{topic['number']}. {topic['title']}",
                callback_data=f"wp_topic::{subject_code}::{topic['id']}"
            )
        ])

    nav_row = []
    if page > 1:
        nav_row.append(
            InlineKeyboardButton("◀ Prev", callback_data=f"wp_topicpage_{subject_code}_{page-1}")
        )
    if page < total_pages:
        nav_row.append(
            InlineKeyboardButton("Next ▶", callback_data=f"wp_topicpage_{subject_code}_{page+1}")
        )
    if nav_row:
        rows.append(nav_row)

    rows.append([InlineKeyboardButton("⬅️ Back to Mode", callback_data=f"wp_back_mode_{subject_code}")])
    rows.append([InlineKeyboardButton("🏠 Back to Main Menu", callback_data="menu:main")])

    return InlineKeyboardMarkup(rows), page, total_pages


def make_wp_review_keyboard(
    has_next: bool,
):
    rows = [
        [
            InlineKeyboardButton(
                "📖 Answer Details",
                callback_data="wp_review_details",
            )
        ]
    ]

    if has_next:
        rows.append(
            [
                InlineKeyboardButton(
                    "➡️ Next Wrong Question",
                    callback_data="wp_review_next",
                )
            ]
        )

    rows.append(
        [
            InlineKeyboardButton(
                "🎓 WAEC / NECO Practice",
                callback_data="waecpractice",
            )
        ]
    )

    return InlineKeyboardMarkup(
        rows
    )

def make_topic_access_keyboard_for_subject(
    subject_code: str,
    has_free_trial: bool,
    has_paid_credits: bool,
):
    rows = []

    if has_free_trial:
        rows.append([InlineKeyboardButton("🎁 Use Free Trial (5 Questions)", callback_data="wp_start_free")])

    if has_paid_credits:
        rows.append([InlineKeyboardButton("✅ Use Paid Credits", callback_data="wp_use_paid")])

    rows.extend([
        [InlineKeyboardButton("💳 Get 50 Questions — ₦100", callback_data="wp_buy_50")],
        [InlineKeyboardButton("💳 Get 100 Questions — ₦200", callback_data="wp_buy_100")],
        [InlineKeyboardButton("💳 Get 150 Questions — ₦300", callback_data="wp_buy_150")],
        [InlineKeyboardButton("💳 Get 200 Questions — ₦400", callback_data="wp_buy_200")],
        [InlineKeyboardButton("⬅️ Back to Topics", callback_data=f"wp_topicpage_{subject_code}_1")],
        [InlineKeyboardButton("🏠 Back to Main Menu", callback_data="menu:main")],
    ])

    return InlineKeyboardMarkup(rows)


def make_after_answer_keyboard(question_order: int):
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    "➡️ Next",
                    callback_data=f"wp_next::{question_order}",
                )
            ],
            [
                InlineKeyboardButton(
                    "📖 Answer Details",
                    callback_data=f"wp_details::{question_order}",
                )
            ],
            [
                InlineKeyboardButton(
                    "🏠 End Practice",
                    callback_data="wp_end_session",
                )
            ],
        ]
    )


def make_after_details_keyboard(question_order: int):
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    "➡️ Next",
                    callback_data=f"wp_next::{question_order}",
                )
            ],
            [
                InlineKeyboardButton(
                    "🏠 End Practice",
                    callback_data="wp_end_session",
                )
            ],
        ]
    )


def make_paid_session_count_keyboard():
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("10", callback_data="wp_paidcount_10"),
                InlineKeyboardButton("20", callback_data="wp_paidcount_20"),
            ],
            [
                InlineKeyboardButton("30", callback_data="wp_paidcount_30"),
                InlineKeyboardButton("50", callback_data="wp_paidcount_50"),
            ],
            [InlineKeyboardButton("⬅️ Back to WAEC / NECO Practice", callback_data="waecpractice")],
            [InlineKeyboardButton("🏠 Back to Main Menu", callback_data="menu:main")],
        ]
    )


# =============================
# Message builders
# =============================
def build_waec_welcome_text(
    free_remaining: int,
    paid_credits: int,
    mock_sessions_available: int,
) -> str:
    safe_free_remaining = md_escape(str(free_remaining))
    safe_paid_credits = md_escape(str(paid_credits))
    safe_mock_sessions = md_escape(str(mock_sessions_available))

    return (
        "🎓 *Welcome to WAEC / NECO Practice*\n\n"
        "This section helps you practise for waec in *two different ways*:\n\n"
        "1\\. *By Topics* \n"
        "   You choose one subject, then choose one topic under that subject, and practise questions from that topic\\.\n\n"
        "2\\. *Mock WAEC / NECO \\(By Subject\\)* \n"
        "   You choose one full subject and answer it like an exam paper\\.\n"
        "   *Use of English* has *60 questions*\\.\n"
        "   *Other subjects* have *40 questions*\\.\n\n"
        "*How payment works:*\n"
        "• *First\\-time users* get *5 free questions* for *By Topics* practice only\n"
        "• *By Topics* uses *paid question credits*\n"
        "• *Mock WAEC / NECO \\(By Subject\\)* does *not* use question credits\n"
        "• *Mock WAEC / NECO \\(By Subject\\)* uses *mock sessions* instead\n"
        "• *1 subject mock \\= 1 mock session*\n\n"
        "*Simple examples:*\n"
        "• If you want to practise *Chemistry \\> Acids, Bases and Salts*, use *By Topics*\n"
        "• If you want to write a full *Chemistry mock exam*, use *Mock WAEC / NECO \\(By Subject\\)*\n\n"
        "*Your current balances:*\n"
        f"🎁 Free questions left: *{safe_free_remaining}*\n"
        f"💳 Paid question credits: *{safe_paid_credits}*\n"
        f"🎟 Mock sessions available: *{safe_mock_sessions}*\n\n"
        "*Disclaimer:*\n"
        "This is an independent study tool and not an official WAEC platform\\.\n\n"
        "Please choose a subject below\\."
    )

# =============================
# Entry point
# =============================
async def waecpractice_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    tg = update.effective_user
    if not tg:
        return

    if update.callback_query:
        try:
            await update.callback_query.answer()
        except Exception:
            pass

    await ensure_waec_user_access(tg.id)
    access = await get_waec_user_access(tg.id)

    free_remaining = int((access or {}).get("free_questions_remaining", 5))
    paid_credits = int((access or {}).get("paid_question_credits", 0))
    mock_sessions_available = int((access or {}).get("mock_sessions_available", 0))

    context.user_data["wp_subject_code"] = None
    context.user_data["wp_mode"] = None
    context.user_data["wp_topic_id"] = None
    context.user_data["wp_topic_page"] = 1

    text_msg = build_waec_welcome_text(
        free_remaining,
        paid_credits,
        mock_sessions_available,
    )

    await update.effective_message.reply_text(
        text_msg,
        parse_mode="MarkdownV2",
        reply_markup=make_waec_subject_keyboard(),
    )


# =============================
# Subject selected
# =============================
async def waec_subject_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not query:
        return

    await query.answer()

    try:
        _, _, subject_code = query.data.split("_", 2)
    except Exception:
        return await query.message.reply_text("⚠️ Invalid subject selection.")

    subject = get_waec_subject_by_code(subject_code)
    if not subject:
        return await query.message.reply_text("⚠️ Subject not found or inactive.")

    context.user_data["wp_subject_code"] = subject_code
    context.user_data["wp_mode"] = None
    context.user_data["wp_topic_id"] = None
    context.user_data["wp_topic_page"] = 1

    await query.message.reply_text(
        f"📘 *You selected:* {subject['name']}\n\n"
        "How would you like to practice?",
        parse_mode="MarkdownV2",
        reply_markup=make_waec_mode_keyboard(subject_code),
    )

# --------------------------------
# waec SUBJECT MOCK SCREEN
# --------------------------------
async def open_waec_subject_mock_screen(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    subject_code: str,
):
    context.user_data["wp_subject_code"] = subject_code
    context.user_data["wp_mode"] = "mock_by_subject"
    context.user_data["wp_topic_id"] = None

    tg = update.effective_user
    user_id = tg.id

    subject = get_waec_subject_by_code(subject_code)
    if not subject:
        return await update.effective_message.reply_text(
            "⚠️ Subject not found\\.",
            parse_mode="MarkdownV2",
        )

    active_session = await get_latest_active_waec_mock_session_for_user(
        user_id=user_id,
        subject_code=subject_code,
    )

    if active_session and not is_waec_mock_time_expired(active_session.get("exam_ends_at")):
        context.user_data["wp_session_id"] = int(active_session["id"])
        context.user_data["wp_session_mode"] = "mock_by_subject"

        next_question_no = max(1, int(active_session.get("current_question_index") or 0) + 1)

        return await update.effective_message.reply_text(
            build_waec_mock_resume_text(
                subject_name=subject["name"],
                next_question_no=next_question_no,
                exam_ends_at=active_session.get("exam_ends_at"),
            ),
            parse_mode="MarkdownV2",
            reply_markup=make_waec_mock_resume_keyboard(),
        )

    mock_sessions_available = await get_waec_mock_sessions_available(user_id)
    question_count = get_waec_mock_question_count(subject_code)
    can_start = mock_sessions_available >= 1

    return await update.effective_message.reply_text(
        build_waec_mock_access_text(
            subject_name=subject["name"],
            question_count=question_count,
            mock_sessions_available=mock_sessions_available,
        ),
        parse_mode="MarkdownV2",
        reply_markup=make_waec_mock_access_keyboard(subject_code, can_start),
    )


async def waec_mock_buy_session_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not query:
        return

    await query.answer()

    data = query.data or ""
    session_count_str = data.replace("wp_mock_buy_", "", 1)

    pricing_map = {
        "1": 100,
        "2": 200,
        "3": 300,
        "4": 400,
        "5": 500,
    }

    if session_count_str not in pricing_map:
        return await query.message.reply_text(
            "⚠️ Invalid mock session package selected\\.",
            parse_mode="MarkdownV2",
        )

    subject_code = context.user_data.get("wp_subject_code")
    if not subject_code:
        return await query.message.reply_text(
            "⚠️ Subject session data missing\\. Please choose your subject again\\.",
            parse_mode="MarkdownV2",
        )

    session_count = int(session_count_str)
    amount = pricing_map[session_count_str]

    user = query.from_user
    tg_id = user.id
    username = user.username or f"user_{tg_id}"
    email = f"{username}@naijaprizegate.ng"

    tx_ref = build_tx_ref("waecMOCKSUBJECT")

    async with get_async_session() as session:
        async with session.begin():
            await create_pending_waec_payment(
                session,
                payment_reference=tx_ref,
                user_id=tg_id,
                amount_paid=amount,
                question_credits_added=0,
                mock_sessions_added=session_count,
                subject_code=subject_code,
                topic_id=None,
                provider="FLUTTERWAVE",
                currency="NGN",
            )

    checkout_url = await create_checkout(
        user_id=tg_id,
        amount=amount,
        username=username,
        email=email,
        tx_ref=tx_ref,
        meta={
            "tg_id": str(tg_id),
            "username": username,
            "product_type": "waecMOCKSUBJECT",
            "subject_code": subject_code,
        },
        product_type="waecMOCKSUBJECT",
    )

    if not checkout_url:
        return await query.message.reply_text(
            "⚠️ Payment service unavailable\\. Please try again shortly\\.",
            parse_mode="MarkdownV2",
        )

    safe_amount = md_escape(str(amount))
    safe_session_count = md_escape(str(session_count))

    await query.message.reply_text(
        f"🎟 *Mock WAEC Session Selected*\n\n"
        f"🧾 Sessions: *{safe_session_count}*\n"
        f"💰 Amount: *₦{safe_amount}*\n\n"
        "After successful payment, your mock session will be added automatically\\.\n\n"
        "Tap below to complete payment\\.",
        parse_mode="MarkdownV2",
        reply_markup=InlineKeyboardMarkup(
            [
                [InlineKeyboardButton("💳 Pay Securely", url=checkout_url)],
                [InlineKeyboardButton("⬅️ Back to Mock Screen", callback_data=f"wp_mode_mock_{subject_code}")],
                [InlineKeyboardButton("🏠 Back to Main Menu", callback_data="menu:main")],
            ]
        ),
    )

# =============================
# Mode selected
# =============================
async def waec_mode_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not query:
        return

    await query.answer()

    data = query.data

    if data.startswith("wp_mode_topics_"):
        subject_code = data.replace("wp_mode_topics_", "", 1)
        context.user_data["wp_subject_code"] = subject_code
        context.user_data["wp_mode"] = "topic_practice"
        context.user_data["wp_topic_page"] = 1

        subject = get_waec_subject_by_code(subject_code)
        kb, page, total_pages = make_topics_keyboard(subject_code, 1)

        safe_subject_name = md_escape(str(subject["name"]))
        safe_page = md_escape(str(page))
        safe_total_pages = md_escape(str(total_pages))

        return await query.message.reply_text(
            f"📚 *{safe_subject_name} Topics*\n\n"
            f"Choose a topic below\\.\n"
            f"_Page {safe_page} of {safe_total_pages}_",
            parse_mode="MarkdownV2",
            reply_markup=kb,
        )

    if data.startswith("wp_mode_mock_"):
        subject_code = data.replace("wp_mode_mock_", "", 1)
        return await open_waec_subject_mock_screen(update, context, subject_code)


# =============================
# Topic pagination
# =============================
async def waec_topic_page_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not query:
        return

    await query.answer()

    try:
        _, _, subject_code, page_str = query.data.split("_", 3)
        page = int(page_str)
    except Exception:
        return await query.message.reply_text(
            "⚠️ Invalid topic page\\.",
            parse_mode="MarkdownV2",
        )

    context.user_data["wp_subject_code"] = subject_code
    context.user_data["wp_topic_page"] = page

    subject = get_waec_subject_by_code(subject_code)
    kb, page, total_pages = make_topics_keyboard(subject_code, page)

    safe_subject_name = md_escape(str(subject["name"]))
    safe_page = md_escape(str(page))
    safe_total_pages = md_escape(str(total_pages))

    await query.message.reply_text(
        f"📚 *{safe_subject_name} Topics*\n\n"
        f"Choose a topic below\\.\n"
        f"_Page {safe_page} of {safe_total_pages}_",
        parse_mode="MarkdownV2",
        reply_markup=kb,
    )


async def send_waec_topic_access_screen(
    message,
    context: ContextTypes.DEFAULT_TYPE,
    subject_code: str,
    topic_id: str,
    user_id: int,
):
    topics = get_waec_subject_topics(subject_code)
    selected_topic = next((t for t in topics if t["id"] == topic_id), None)

    if not selected_topic:
        return await message.reply_text(
            "⚠️ Topic not found\\.",
            parse_mode="MarkdownV2",
        )

    context.user_data["wp_subject_code"] = subject_code
    context.user_data["wp_topic_id"] = topic_id

    await ensure_waec_user_access(user_id)
    access = await get_waec_user_access(user_id)

    free_remaining = int((access or {}).get("free_questions_remaining", 0))
    paid_credits = int((access or {}).get("paid_question_credits", 0))
    has_free_trial = free_remaining > 0
    has_paid_credits = paid_credits > 0

    safe_topic_title = md_escape(str(selected_topic["title"]))
    safe_free_remaining = md_escape(str(free_remaining))
    safe_paid_credits = md_escape(str(paid_credits))

    await message.reply_text(
        f"✅ Topic selected: *{safe_topic_title}*\n\n"
        f"🎁 Free questions left: *{safe_free_remaining}*\n"
        f"💳 Paid question credits: *{safe_paid_credits}*\n\n"
        "Choose how you want to continue:",
        parse_mode="MarkdownV2",
        reply_markup=make_topic_access_keyboard_for_subject(
            subject_code,
            has_free_trial,
            has_paid_credits,
        ),
    )

async def waec_topic_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not query:
        return

    await query.answer()

    try:
        _, subject_code, topic_id = query.data.split("::")
    except Exception:
        return await query.message.reply_text(
            "⚠️ Invalid topic selection\\.",
            parse_mode="MarkdownV2",
        )

    await send_waec_topic_access_screen(
        query.message,
        context,
        subject_code=subject_code,
        topic_id=topic_id,
        user_id=update.effective_user.id,
    )


# =============================
# Free trial start
# =============================
async def waec_start_free_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not query:
        return

    await query.answer()

    tg = update.effective_user
    user_id = tg.id

    subject_code = context.user_data.get("wp_subject_code")
    topic_id = context.user_data.get("wp_topic_id")

    if not subject_code or not topic_id:
        return await query.message.reply_text(
            "⚠️ Topic session data missing\\. Please choose your subject and topic again\\.",
            parse_mode="MarkdownV2",
            reply_markup=make_waec_subject_keyboard(),
        )

    access = await get_waec_user_access(user_id)
    free_remaining = int((access or {}).get("free_questions_remaining", 0))

    if free_remaining <= 0:
        return await query.message.reply_text(
            "⚠️ You have no free waec questions left\\.\n\nPlease buy a question pack to continue\\.",
            parse_mode="MarkdownV2",
        )

    requested_count = min(5, free_remaining)

    seen_question_ids = await get_seen_question_ids_for_topic(
        user_id=user_id,
        subject_code=subject_code,
        topic_id=topic_id,
    )

    batch = prepare_waec_topic_question_batch(
        subject_code=subject_code,
        topic_id=topic_id,
        requested_count=requested_count,
        seen_question_ids=seen_question_ids,
    )

    if batch["cycle_reset"]:
        await reset_topic_history(user_id, subject_code, topic_id)

    selected_questions = batch["selected_questions"]
    selected_question_ids = batch["selected_question_ids"]

    if not selected_questions:
        return await query.message.reply_text(
            "⚠️ No active questions found for this topic yet\\.",
            parse_mode="MarkdownV2",
        )

    session_id = await create_waec_session(
        user_id=user_id,
        subject_code=subject_code,
        topic_id=topic_id,
        question_target=len(selected_questions),
        mode="topic_practice",
    )

    context.user_data["wp_session_id"] = session_id
    context.user_data["wp_session_mode"] = "free_trial"
    context.user_data["wp_question_batch"] = selected_questions
    context.user_data["wp_question_ids"] = selected_question_ids
    context.user_data["wp_current_index"] = 0
    context.user_data["wp_session_target"] = len(selected_questions)
    context.user_data["wp_correct_count"] = 0
    context.user_data["wp_wrong_count"] = 0
    context.user_data["wp_wrong_questions"] = []
    context.user_data["wp_current_question"] = None
    context.user_data["wp_answered_current"] = False
    context.user_data["wp_served_question_ids"] = []
    context.user_data["wp_shown_passages"] = []
    context.user_data["wp_last_passage"] = None
    context.user_data["wp_last_passage_id_shown"] = ""
    context.user_data["wp_active_passage_message_id"] = None

    topic = next((t for t in get_waec_subject_topics(subject_code) if t["id"] == topic_id), None)
    topic_title = topic["title"] if topic else topic_id

    subject = get_waec_subject_by_code(subject_code)
    subject_name = subject["name"] if subject else subject_code

    safe_subject_name = md_escape(str(subject_name))
    safe_topic_title = md_escape(str(topic_title))
    safe_question_count = md_escape(str(len(selected_questions)))

    reset_note = (
        "\n♻️ Topic cycle reset because you already exhausted this topic before\\."
        if batch["cycle_reset"]
        else ""
    )

    await query.message.reply_text(
        f"🎉 *Free Trial Started*\n\n"
        f"📘 Subject: *{safe_subject_name}*\n"
        f"🧪 Topic: *{safe_topic_title}*\n"
        f"📚 Questions in this session: *{safe_question_count}*"
        f"{reset_note}\n\n"
        "Next step: we will now start serving Question 1\\.",
        parse_mode="MarkdownV2",
        reply_markup=InlineKeyboardMarkup(
            [
                [InlineKeyboardButton("▶ Start Questions", callback_data="wp_serve_first")],
                [InlineKeyboardButton("🏠 Back to Main Menu", callback_data="menu:main")],
            ]
        ),
    )


# =============================
# Buy question pack
# =============================
async def waec_buy_pack_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not query:
        return

    await query.answer()

    data = query.data
    pack_size = data.replace("wp_buy_", "", 1)

    pricing_map = {
        "50": 100,
        "100": 200,
        "150": 300,
        "200": 400,
    }

    if pack_size not in pricing_map:
        return await query.message.reply_text(
            "⚠️ Invalid waec package selected\\.",
            parse_mode="MarkdownV2",
        )

    amount = pricing_map[pack_size]
    credits = calculate_waec_credits(amount)

    user = query.from_user
    tg_id = user.id
    username = user.username or f"user_{tg_id}"
    email = f"{username}@naijaprizegate.ng"

    subject_code = context.user_data.get("wp_subject_code")
    topic_id = context.user_data.get("wp_topic_id")

    tx_ref = build_tx_ref("waec")

    async with get_async_session() as session:
        await create_pending_waec_payment(
            session,
            payment_reference=tx_ref,
            user_id=tg_id,
            amount_paid=amount,
            question_credits_added=credits,
            subject_code=subject_code,
            topic_id=topic_id,
            provider="FLUTTERWAVE",
            currency="NGN",
        )
        await session.commit()

    checkout_url = await create_checkout(
        user_id=tg_id,
        amount=amount,
        username=username,
        email=email,
        tx_ref=tx_ref,
        meta={
            "tg_id": str(tg_id),
            "username": username,
            "product_type": "waec",
            "subject_code": str(subject_code) if subject_code else "",
            "topic_id": str(topic_id) if topic_id else "",
        },
        product_type="waec",
    )

    if not checkout_url:
        async with get_async_session() as session:
            await session.execute(
                text("""
                    update waec_payments
                    set
                        payment_status = 'expired',
                        updated_at = now()
                    where payment_reference = :payment_reference
                        and lower(coalesce(payment_status, '')) = 'pending'
                """),
                {"payment_reference": tx_ref},
            )
            await session.commit()

        return await query.message.reply_text(
            "⚠️ Payment service unavailable\\. Please try again shortly\\.",
            parse_mode="MarkdownV2",
        )

    safe_credits = md_escape(str(credits))
    safe_amount = md_escape(str(amount))

    await query.message.reply_text(
        f"💳 *waec Question Pack Selected*\n\n"
        f"📚 Questions: *{safe_credits}*\n"
        f"💰 Amount: *₦{safe_amount}*\n\n"
        "After successful payment, your waec question credits will be added automatically\\.\n\n"
        "Tap below to complete payment\\.",
        parse_mode="MarkdownV2",
        reply_markup=InlineKeyboardMarkup(
            [
                [InlineKeyboardButton("💳 Pay Securely", url=checkout_url)],
                [InlineKeyboardButton("⬅️ Back to WAEC / NECO Practice", callback_data="waecpractice")],
                [InlineKeyboardButton("🏠 Back to Main Menu", callback_data="menu:main")],
            ]
        ),
    )


def get_wp_passage_id(question: dict) -> str:
    """
    Return a stable passage identifier for a question.
    Prefer explicit passage_id. Fall back to question_type + passage text.
    """
    passage_id = str(question.get("passage_id") or "").strip()
    if passage_id:
        return passage_id

    passage = str(question.get("passage") or "").strip()
    question_type = str(question.get("question_type") or "").strip().lower()

    if passage and question_type in {"comprehension_mcq", "summary_mcq"}:
        return f"{question_type}::{passage[:120]}"

    return ""


def question_has_passage(question: dict) -> bool:
    passage = str(question.get("passage") or "").strip()
    question_type = str(question.get("question_type") or "").strip().lower()
    return bool(passage and question_type in {"comprehension_mcq", "summary_mcq"})


def should_show_wp_passage_for_question(
    question: dict,
    context: ContextTypes.DEFAULT_TYPE,
) -> bool:
    """
    Show passage only if:
    - the question belongs to a passage block, and
    - it is a different passage from the last shown one
    """
    if not question_has_passage(question):
        return False

    current_passage_id = get_wp_passage_id(question)
    last_passage_id = str(context.user_data.get("wp_last_passage_id_shown") or "").strip()

    return current_passage_id != last_passage_id


def mark_wp_passage_as_shown(question: dict, context: ContextTypes.DEFAULT_TYPE) -> None:
    context.user_data["wp_last_passage_id_shown"] = get_wp_passage_id(question)


def store_wp_passage_message_id(
    *,
    message_id: int | None,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    context.user_data["wp_active_passage_message_id"] = message_id


async def clear_wp_passage_message(
    *,
    chat_id: int,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    passage_message_id = context.user_data.get("wp_active_passage_message_id")
    if not passage_message_id:
        return

    try:
        await context.bot.delete_message(
            chat_id=chat_id,
            message_id=int(passage_message_id),
        )
    except Exception:
        pass

    context.user_data["wp_active_passage_message_id"] = None
    context.user_data["wp_last_passage_id_shown"] = ""


def get_wp_passage_question_range(batch: list[dict], current_index: int) -> tuple[int, int]:
    """
    For the current question, find the full contiguous block of questions
    that belong to the same passage.
    Returns 1-based question numbers.
    """
    if current_index < 0 or current_index >= len(batch):
        return (current_index + 1, current_index + 1)

    current_question = batch[current_index]
    current_passage_id = get_wp_passage_id(current_question)

    if not current_passage_id:
        q_no = current_index + 1
        return (q_no, q_no)

    start = current_index
    end = current_index

    # scan backward
    i = current_index - 1
    while i >= 0:
        if get_wp_passage_id(batch[i]) == current_passage_id:
            start = i
            i -= 1
        else:
            break

    # scan forward
    i = current_index + 1
    while i < len(batch):
        if get_wp_passage_id(batch[i]) == current_passage_id:
            end = i
            i += 1
        else:
            break

    return (start + 1, end + 1)


def build_wp_passage_text(
    *,
    subject_name: str,
    question_start: int,
    question_end: int,
    total_questions: int,
    exam_ends_at,
    question: dict,
) -> str:
    safe_subject_name = md_escape(str(subject_name))
    safe_q_start = md_escape(str(question_start))
    safe_q_end = md_escape(str(question_end))
    safe_total = md_escape(str(total_questions))

    passage_title = str(question.get("passage_title") or "Passage").strip()
    passage_text = str(question.get("passage") or "").strip()

    safe_passage_title = md_escape(passage_title)
    safe_passage_text = md_escape(passage_text)

    lines = [
        "📝 *Mock WAEC / NECO*" if str(question.get("_session_mode") or "") == "mock_by_subject" else "📘 *WAEC / NECO Practice*",
        "",
        f"Subject: *{safe_subject_name}*",
        f"Questions: *{safe_q_start} \\- {safe_q_end} of {safe_total}*",
    ]

    if exam_ends_at:
        safe_remaining = md_escape(str(format_waec_mock_time_remaining(exam_ends_at)))
        lines.append(f"⏱ Time remaining: *{safe_remaining}*")

    lines.extend([
        "",
        f"Passage Title: *{safe_passage_title}*",
        "",
        "Passage:",
        safe_passage_text,
    ])

    return "\n".join(lines)


# =============================
# Question serving
# =============================
async def send_current_waec_question(update: Update, context: ContextTypes.DEFAULT_TYPE):
    session_mode = context.user_data.get("wp_session_mode")
    session_id = context.user_data.get("wp_session_id")
    batch = context.user_data.get("wp_question_batch") or []
    current_index = int(context.user_data.get("wp_current_index", 0))

    # Reload mock paper from DB if needed
    if session_mode == "mock_by_subject" and not batch and session_id:
        paper_rows = await get_waec_session_paper(int(session_id))
        batch = build_waec_batch_from_paper_rows(paper_rows)
        context.user_data["wp_question_batch"] = batch
        context.user_data["wp_question_ids"] = [str(q.get("id")) for q in batch if q.get("id")]

    if not batch:
        return await update.effective_message.reply_text(
            "⚠️ No active waec question session found\\.",
            parse_mode="MarkdownV2",
        )

    session_row = None
    if session_mode == "mock_by_subject" and session_id:
        session_row = await get_waec_session_by_id(int(session_id))
        if not session_row:
            return await update.effective_message.reply_text(
                "⚠️ Mock session could not be reloaded\\.",
                parse_mode="MarkdownV2",
            )

        if is_waec_mock_time_expired(session_row.get("exam_ends_at")):
            await clear_wp_passage_message(
                chat_id=update.effective_message.chat_id,
                context=context,
            )
            await complete_waec_session(int(session_id))

            total = len(batch)
            correct_count = int(session_row.get("correct_count") or 0)
            wrong_count = int(session_row.get("wrong_count") or 0)
            score_100 = calculate_waec_score_over_100(correct_count, total)
            grade = get_waec_grade_from_score(score_100)

            safe_total = md_escape(str(total))
            safe_correct_count = md_escape(str(correct_count))
            safe_wrong_count = md_escape(str(wrong_count))
            safe_score_100 = md_escape(str(score_100))

            safe_percentage = md_escape(
                str(score_100)
            )

            safe_grade = md_escape(grade)

            if score_100 >= 70:

                outro = (
                    "🌟 Excellent performance\\!\n\n"
                    "You demonstrated a strong understanding of this subject\\. Keep it up\\."
                )

            elif score_100 >= 50:

                outro = (
                    "👍 Good performance\\!\n\n"
                    "You passed this subject\\. Review the questions you missed and aim even higher next time\\."
                )

            else:

                outro = (
                    "📚 More practice is needed\\.\n\n"
                    "Review your wrong answers carefully and try again\\. Improvement comes with practice\\."
                )

            return await update.effective_message.reply_text(
                f"⏰ *Mock time is up\\.*\n\n"
                f"📚 Total Questions: *{safe_total}*\n"
                f"✅ Correct: *{safe_correct_count}*\n"
                f"❌ Wrong: *{safe_wrong_count}*\n"
                f"💯 Score: *{safe_score_100}/100 \\({safe_percentage}%\\)*\n"
                f"🏅 Grade: *{safe_grade}*\n\n"
                f"{outro}",
                parse_mode="MarkdownV2",
                reply_markup=InlineKeyboardMarkup(
                    [
                        [InlineKeyboardButton("🎓 WAEC / NECO Practice", callback_data="waecpractice")],
                        [InlineKeyboardButton("🏠 Back to Main Menu", callback_data="menu:main")],
                    ]
                ),
            )

    if current_index >= len(batch):
        await clear_wp_passage_message(
            chat_id=update.effective_message.chat_id,
            context=context,
        )

        if session_id:
            await complete_waec_session(int(session_id))

        correct_count = int(context.user_data.get("wp_correct_count", 0))
        wrong_count = int(context.user_data.get("wp_wrong_count", 0))
        total = len(batch)

        score_100 = calculate_waec_score_over_100(correct_count, total)
        grade = get_waec_grade_from_score(score_100)

        safe_total = md_escape(str(total))
        safe_correct_count = md_escape(str(correct_count))
        safe_wrong_count = md_escape(str(wrong_count))
        safe_score_100 = md_escape(str(score_100))

        safe_percentage = md_escape(
            str(score_100)
        )

        safe_grade = md_escape(grade)

        title = "✅ *Mock Completed*" if session_mode == "mock_by_subject" else "✅ *Practice Completed*"
        if score_100 >= 70:

            outro = (
                "🌟 Excellent performance\\!\n\n"
                "You demonstrated a strong understanding of this topic\\. Keep it up\\."
            )

        elif score_100 >= 50:

            outro = (
                "👍 Good performance\\!\n\n"
                "You passed this topic\\. Review the questions you missed and aim even higher next time\\."
            )

        else:

            outro = (
                "📚 More practice is needed\\.\n\n"
                "Review your wrong answers carefully and try this topic again\\. Improvement comes with practice\\."
            )

        wrong_questions = context.user_data.get(
            "wp_wrong_questions",
            [],
        )

        completion_rows = []

        if wrong_questions:
            completion_rows.append(
                [
                    InlineKeyboardButton(
                        "📖 Review Wrong Answers",
                        callback_data="wp_review_wrong",
                    )
                ]
            )

        completion_rows.extend(
            [
                [
                    InlineKeyboardButton(
                        "🎓 WAEC / NECO Practice",
                        callback_data="waecpractice",
                    )
                ],
                [
                    InlineKeyboardButton(
                        "🏠 Back to Main Menu",
                        callback_data="menu:main",
                    )
                ],
            ]
        )

        return await update.effective_message.reply_text(
            f"{title}\n\n"
            f"📚 Total Questions: *{safe_total}*\n"
            f"✅ Correct: *{safe_correct_count}*\n"
            f"❌ Wrong: *{safe_wrong_count}*\n"
            f"💯 Score: *{safe_score_100}/100 \\({safe_percentage}%\\)*\n"
            f"🏅 Grade: *{safe_grade}*\n\n"
            f"{outro}",
            parse_mode="MarkdownV2",
            reply_markup=InlineKeyboardMarkup(
                completion_rows
            ),
        )

    question = batch[current_index]

    question_id = str(question["id"])
    user_id = update.effective_user.id
    subject_code = context.user_data.get("wp_subject_code")
    topic_id = str(question.get("topic_id") or context.user_data.get("wp_topic_id") or "__mock_subject__")
    served_question_ids = context.user_data.get("wp_served_question_ids", [])

    # Charge and record history when question is served, not when answered
    if question_id not in served_question_ids:
        if session_mode == "free_trial":
            deducted = await deduct_one_free_question(user_id)
            if not deducted:
                return await update.effective_message.reply_text(
                    "⚠️ You have no free question balance left\\.\n\nPlease buy a question pack to continue\\.",
                    parse_mode="MarkdownV2",
                )

            await add_question_to_topic_history(
                user_id=user_id,
                subject_code=subject_code,
                topic_id=topic_id,
                question_id=question_id,
            )

            if session_id:
                await increment_waec_session_served(int(session_id))

        elif session_mode == "paid_session":
            deducted = await deduct_one_paid_question(user_id)
            if not deducted:
                return await update.effective_message.reply_text(
                    "⚠️ You have no paid waec question credits left\\.\n\nPlease buy another question pack to continue\\.",
                    parse_mode="MarkdownV2",
                )

            await add_question_to_topic_history(
                user_id=user_id,
                subject_code=subject_code,
                topic_id=topic_id,
                question_id=question_id,
            )

            if session_id:
                await increment_waec_session_served(int(session_id))

        elif session_mode == "mock_by_subject":
            if session_id:
                await increment_waec_session_served(int(session_id))

        served_question_ids.append(question_id)
        context.user_data["wp_served_question_ids"] = served_question_ids

    context.user_data["wp_current_question"] = question
    context.user_data["wp_answered_current"] = False

    if session_mode == "mock_by_subject" and session_id:
        await set_waec_session_current_question_index(int(session_id), current_index)

    subject = get_waec_subject_by_code(subject_code) or {"name": subject_code}
    subject_name = subject.get("name", subject_code)

    # Tag question with session mode for builder
    question["_session_mode"] = session_mode

    # CASE 1: current question belongs to a passage block
    if question_has_passage(question):
        if should_show_wp_passage_for_question(question, context):
            passage_start, passage_end = get_wp_passage_question_range(batch, current_index)

            passage_text_msg = build_wp_passage_text(
                subject_name=subject_name,
                question_start=passage_start,
                question_end=passage_end,
                total_questions=len(batch),
                exam_ends_at=(session_row or {}).get("exam_ends_at") if session_mode == "mock_by_subject" else None,
                question=question,
            )

            mark_wp_passage_as_shown(question, context)

            sent_passage = await update.effective_message.reply_text(
                passage_text_msg,
                parse_mode="MarkdownV2",
            )

            store_wp_passage_message_id(
                message_id=sent_passage.message_id,
                context=context,
            )

    # CASE 2: current question does not belong to a passage block
    else:
        await clear_wp_passage_message(
            chat_id=update.effective_message.chat_id,
            context=context,
        )

    options = question.get("options", {})

    safe_question_text = md_escape(str(question.get("question") or "Question unavailable."))
    safe_question_no = md_escape(str(current_index + 1))
    safe_total = md_escape(str(len(batch)))

    header_lines = []
    if session_mode == "mock_by_subject":
        remaining = format_waec_mock_time_remaining((session_row or {}).get("exam_ends_at"))
        safe_remaining = md_escape(str(remaining))
        header_lines.append("📝 *Mock WAEC / NECO \\(By Subject\\)*")
        header_lines.append(f"⏱ Time Remaining: *{safe_remaining}*")
    else:
        header_lines.append("📘 *WAEC / NECO Practice*")

    header_lines.append(f"Question {safe_question_no} of {safe_total}")

    option_lines = []
    for key in ["A", "B", "C", "D", "E"]:
        if key in options:
            safe_option_text = md_escape(str(options[key]))
            option_lines.append(f"{key}\\. {safe_option_text}")

    text_msg = (
        "\n".join(header_lines)
        + "\n\n"
        + f"{safe_question_text}\n\n"
        + "\n".join(option_lines)
    )

    question_order = current_index + 1

    rows = []
    answer_row = []

    for key in ["A", "B", "C", "D", "E"]:
        if key in options:
            answer_row.append(
                InlineKeyboardButton(key, callback_data=f"wp_ans::{question_order}::{key}")
            )
            if len(answer_row) == 2:
                rows.append(answer_row)
                answer_row = []

    if answer_row:
        rows.append(answer_row)

    rows.append([InlineKeyboardButton("🏠 End Practice", callback_data="wp_end_session")])

    await update.effective_message.reply_text(
        text_msg,
        parse_mode="MarkdownV2",
        reply_markup=InlineKeyboardMarkup(rows),
    )



# ----------------------------------------
# waec Serve First Handler
# ----------------------------------------
async def waec_serve_first_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query

    if query:
        await query.answer()

    if context.user_data.get(
        "wp_first_question_started",
        False,
    ):
        return

    context.user_data[
        "wp_first_question_started"
    ] = True

    await send_current_waec_question(update, context)



# =============================
# Answer handling
# =============================
from telegram.error import BadRequest


async def waec_answer_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query

    if not query:
        return

    # Safely acknowledge callback immediately
    try:
        await query.answer()

    except BadRequest as e:

        error_text = str(e).lower()

        if (
            "query is too old" in error_text
            or "response timeout expired" in error_text
            or "query id is invalid" in error_text
        ):

            logger.warning(
                f"Expired WAEC callback ignored. "
                f"user_id={query.from_user.id}, "
                f"data={query.data}"
            )

            return

        raise

    # Prevent duplicate answers
    if context.user_data.get("wp_answered_current", False):
        return

    # Lock immediately to prevent rapid double taps
    context.user_data["wp_answered_current"] = True

    try:

        try:
            _, clicked_question_order, selected_option = (
                query.data.split("::")
            )

            clicked_question_order = int(
                clicked_question_order
            )

        except Exception:

            context.user_data["wp_answered_current"] = False

            return await query.message.reply_text(
                "⚠️ Invalid answer selection\\.",
                parse_mode="MarkdownV2",
            )

        question = context.user_data.get("wp_current_question")

        if not question:

            context.user_data["wp_answered_current"] = False

            return await query.message.reply_text(
                "⚠️ No active question found\\.",
                parse_mode="MarkdownV2",
            )

        expected_question_order = (
            int(
                context.user_data.get(
                    "wp_current_index",
                    0,
                )
            )
            + 1
        )

        if clicked_question_order != expected_question_order:

            context.user_data[
                "wp_answered_current"
            ] = False

            return await query.answer(
                "⚠️ This answer button belongs to an older question.",
                show_alert=True,
            )

        user_id = update.effective_user.id

        session_id_raw = context.user_data.get("wp_session_id")

        if not session_id_raw:

            context.user_data["wp_answered_current"] = False

            return await query.message.reply_text(
                "⚠️ Session expired\\. Please start again from WAEC / NECO Practice\\.",
                parse_mode="MarkdownV2",
            )

        session_id = int(session_id_raw)

        session_mode = context.user_data.get("wp_session_mode")

        subject_code = context.user_data.get("wp_subject_code")

        topic_id = str(
            question.get("topic_id")
            or context.user_data.get("wp_topic_id")
            or "__mock_subject__"
        )

        question_id = str(question["id"])

        correct_option = str(
            question["answer"]
        ).strip().upper()

        selected_option = str(
            selected_option
        ).strip().upper()

        is_correct = (
            selected_option == correct_option
        )

        question_order = (
            int(
                context.user_data.get(
                    "wp_current_index",
                    0,
                )
            )
            + 1
        )

        await record_waec_attempt(
            session_id=session_id,
            user_id=user_id,
            subject_code=subject_code,
            topic_id=topic_id,
            question_id=question_id,
            selected_option=selected_option,
            correct_option=correct_option,
            is_correct=is_correct,
        )

        await increment_waec_session_result(
            session_id,
            is_correct,
        )

        if session_mode == "mock_by_subject":

            async with get_async_session() as session:

                async with session.begin():

                    await session.execute(
                        text("""
                            UPDATE waec_session_questions
                            SET
                                selected_option = :selected_option,
                                is_correct = :is_correct,
                                updated_at = NOW()
                            WHERE session_id = :session_id
                              AND question_order = :question_order
                        """),
                        {
                            "session_id": session_id,
                            "question_order": question_order,
                            "selected_option": selected_option,
                            "is_correct": is_correct,
                        },
                    )

        context.user_data[
            "wp_last_selected_option"
        ] = selected_option

        context.user_data[
            "wp_last_correct_option"
        ] = correct_option

        context.user_data[
            "wp_last_answered_question"
        ] = question

        context.user_data[
            "wp_last_answered_question_order"
        ] = question_order

        if is_correct:

            context.user_data[
                "wp_correct_count"
            ] = (
                int(
                    context.user_data.get(
                        "wp_correct_count",
                        0,
                    )
                )
                + 1
            )

            result_text = (
                "✅ *Correct\\!*"
            )

        else:

            context.user_data[
                "wp_wrong_count"
            ] = (
                int(
                    context.user_data.get(
                        "wp_wrong_count",
                        0,
                    )
                )
                + 1
            )

            # Store wrong question for review later
            wrong_questions = context.user_data.get(
                "wp_wrong_questions",
                [],
            )

            wrong_questions.append(
                {
                    "question": question,
                    "selected_option": selected_option,
                    "correct_option": correct_option,
                }
            )

            context.user_data[
                "wp_wrong_questions"
            ] = wrong_questions

            safe_correct_option = md_escape(
                correct_option
            )

            safe_correct_option_text = md_escape(
                str(
                    question["options"].get(
                        correct_option,
                        "---",
                    )
                )
            )

            result_text = (
                f"❌ *Wrong\\!*\n\n"
                f"Correct answer: "
                f"*{safe_correct_option}* "
                f"\\- {safe_correct_option_text}"
            )

        await query.message.reply_text(
            result_text,
            parse_mode="MarkdownV2",
            reply_markup=make_after_answer_keyboard(
                question_order
            ),
        )

    except Exception:

        # Release lock if processing failed
        context.user_data[
            "wp_answered_current"
        ] = False

        logger.exception(
            f"Error processing WAEC answer. "
            f"user_id={user_id}"
        )

        raise



# --------------------------------------------
# WAEC Answer Details Handler
# --------------------------------------------
async def waec_answer_details_handler(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    query = update.callback_query

    if not query:
        return

    await query.answer()

    if context.user_data.get(
        "wp_details_opened",
        False,
    ):
        return

    try:
        _, question_order_str = query.data.split(
            "::",
            1,
        )

        clicked_question_order = int(
            question_order_str
        )

    except Exception:
        return await query.message.reply_text(
            "⚠️ Invalid answer details request\\.",
            parse_mode="MarkdownV2",
        )

    expected_question_order = int(
        context.user_data.get(
            "wp_last_answered_question_order",
            0,
        )
    )

    if clicked_question_order != expected_question_order:
        return await query.message.reply_text(
            "⚠️ These answer details are no longer active\\. "
            "Please use the latest question controls\\.",
            parse_mode="MarkdownV2",
        )

    # Use the most recently answered question.
    question = (
        context.user_data.get("wp_last_answered_question")
        or context.user_data.get("wp_current_question")
    )

    if not question:
        return await query.message.reply_text(
            "⚠️ No answered question found\\.",
            parse_mode="MarkdownV2",
        )

    context.user_data[
        "wp_details_opened"
    ] = True

    explanation = question.get("explanation", {})

    question_restate = str(
        explanation.get("question_restate", "")
    ).strip()

    principle = str(
        explanation.get("principle", "")
    ).strip()

    steps = explanation.get("steps", [])

    if not isinstance(steps, list):
        steps = []

    why_other_options_are_wrong = explanation.get(
        "why_other_options_are_wrong",
        []
    )

    if not isinstance(
        why_other_options_are_wrong,
        list,
    ):
        why_other_options_are_wrong = []

    final_answer = str(
        explanation.get("final_answer", "")
    ).strip()

    exam_tip = str(
        explanation.get("exam_tip", "")
    ).strip()

    simple_explanation = str(
        explanation.get("simple_explanation", "")
    ).strip()

    tutorial_reference = str(
        explanation.get("tutorial_reference", "")
    ).strip()

    lines = ["📚 *Answer Details*\n"]

    # ----------------------------------------
    # Question Restated
    # ----------------------------------------
    if question_restate:
        lines.append(
            f"*Question Restated*\n"
            f"{md_escape(question_restate)}\n"
        )

    # ----------------------------------------
    # Principle
    # ----------------------------------------
    if principle:
        lines.append(
            f"*Principle*\n"
            f"{md_escape(principle)}\n"
        )

    # ----------------------------------------
    # Step-by-step Solution
    # ----------------------------------------
    if steps:
        lines.append("*Step\\-by\\-step Solution*")

        for i, step in enumerate(
            steps,
            start=1,
        ):
            lines.append(
                f"{i}\\. "
                f"{md_escape(str(step))}"
            )

        lines.append("")

    # ----------------------------------------
    # Why Other Options Are Wrong
    # ----------------------------------------
    if why_other_options_are_wrong:
        lines.append(
            "*Why Other Options Are Wrong*"
        )

        for item in (
            why_other_options_are_wrong
        ):
            lines.append(
                f"\\- {md_escape(str(item))}"
            )

        lines.append("")

    # ----------------------------------------
    # Final Answer
    # ----------------------------------------
    if final_answer:
        lines.append("━━━━━━━━━━━━")

        lines.append(
            f"*Final Answer*\n"
            f"{md_escape(final_answer)}"
        )

        lines.append("")
        lines.append("━━━━━━━━━━━━")

    # ----------------------------------------
    # Exam Tip
    # ----------------------------------------
    if exam_tip:
        lines.append(
            f"*Exam Tip*\n"
            f"{md_escape(exam_tip)}\n"
        )

    # ----------------------------------------
    # Simple Explanation
    # ----------------------------------------
    if simple_explanation:
        lines.append(
            f"*Simple Explanation*\n"
            f"{md_escape(simple_explanation)}\n"
        )

    # ----------------------------------------
    # Tutorial Recommendation
    # ----------------------------------------
    if tutorial_reference:
        lines.append(
            f"*Tutorial Recommendation*\n"
            f"{md_escape(tutorial_reference)}"
        )

    question_order = (
        int(
            context.user_data.get(
                "wp_current_index",
                0,
            )
        )
        + 1
    )

    details_text = "\n".join(lines)

    await send_long_markdown_message(
        query.message,
        details_text,
        reply_markup=make_after_details_keyboard(
            question_order,
        ),
    )


# ----------------------------------
# WAEC Review Details Handler
# ---------------------------------
async def wp_review_details_handler(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    query = update.callback_query

    if not query:
        return

    await query.answer()

    if context.user_data.get(
        "wp_review_details_opened",
        False,
    ):
        return

    question = context.user_data.get(
        "wp_review_question"
    )

    if not question:
        return await query.message.reply_text(
            "⚠️ No review question found\\.",
            parse_mode="MarkdownV2",
        )

    context.user_data[
        "wp_review_details_opened"
    ] = True

    explanation = question.get(
        "explanation",
        {},
    )

    question_restate = str(
        explanation.get(
            "question_restate",
            "",
        )
    ).strip()

    principle = str(
        explanation.get(
            "principle",
            "",
        )
    ).strip()

    steps = explanation.get(
        "steps",
        [],
    )

    if not isinstance(
        steps,
        list,
    ):
        steps = []

    why_other_options_are_wrong = (
        explanation.get(
            "why_other_options_are_wrong",
            [],
        )
    )

    if not isinstance(
        why_other_options_are_wrong,
        list,
    ):
        why_other_options_are_wrong = []

    final_answer = str(
        explanation.get(
            "final_answer",
            "",
        )
    ).strip()

    exam_tip = str(
        explanation.get(
            "exam_tip",
            "",
        )
    ).strip()

    simple_explanation = str(
        explanation.get(
            "simple_explanation",
            "",
        )
    ).strip()

    tutorial_reference = str(
        explanation.get(
            "tutorial_reference",
            "",
        )
    ).strip()

    lines = [
        "📚 *Answer Details*\n"
    ]

    if question_restate:
        lines.append(
            f"*Question Restated*\n"
            f"{md_escape(question_restate)}\n"
        )

    if principle:
        lines.append(
            f"*Principle*\n"
            f"{md_escape(principle)}\n"
        )

    if steps:
        lines.append(
            "*Step\\-by\\-step Solution*"
        )

        for i, step in enumerate(
            steps,
            start=1,
        ):
            lines.append(
                f"{i}\\. "
                f"{md_escape(str(step))}"
            )

    if why_other_options_are_wrong:
        lines.append(
            ""
        )

        lines.append(
            "*Why Other Options Are Wrong*"
        )

        for item in (
            why_other_options_are_wrong
        ):
            lines.append(
                f"\\- "
                f"{md_escape(str(item))}"
            )

    if final_answer:
        lines.append("")
        lines.append("━━━━━━━━━━━━")

        lines.append(
            f"*Final Answer*\n"
            f"{md_escape(final_answer)}"
        )

        lines.append("━━━━━━━━━━━━")

    if exam_tip:
        lines.append(
            f"\n*Exam Tip*\n"
            f"{md_escape(exam_tip)}"
        )

    if simple_explanation:
        lines.append(
            f"\n*Simple Explanation*\n"
            f"{md_escape(simple_explanation)}"
        )

    if tutorial_reference:
        lines.append(
            f"\n*Tutorial Recommendation*\n"
            f"{md_escape(tutorial_reference)}"
        )

    wrong_questions = context.user_data.get(
        "wp_wrong_questions",
        [],
    )

    current_index = int(
        context.user_data.get(
            "wp_review_index",
            0,
        )
    )

    has_next = (
        current_index
        < len(wrong_questions) - 1
    )

    details_text = "\n".join(lines)

    await send_long_markdown_message(
        query.message,
        details_text,
        reply_markup=make_wp_review_keyboard(
            has_next=has_next,
        ),
    )


# ----------------------------------
# WAEC Review Wrong Handler
# ---------------------------------
async def wp_review_wrong_handler(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    query = update.callback_query

    if not query:
        return

    await query.answer()

    wrong_questions = context.user_data.get(
        "wp_wrong_questions",
        [],
    )

    if not wrong_questions:
        return await query.message.reply_text(
            "⚠️ No wrong answers found\\.",
            parse_mode="MarkdownV2",
        )

    context.user_data[
        "wp_review_index"
    ] = 0

    review_item = wrong_questions[0]

    question = review_item[
        "question"
    ]

    selected_option = review_item[
        "selected_option"
    ]

    correct_option = review_item[
        "correct_option"
    ]

    context.user_data[
        "wp_review_question"
    ] = question

    question_text = md_escape(
        str(
            question.get(
                "question",
                "Question unavailable.",
            )
        )
    )

    options = question.get(
        "options",
        {},
    )

    option_lines = []

    for key in ["A", "B", "C", "D", "E"]:

        if key in options:

            option_lines.append(
                f"{key}\\. "
                f"{md_escape(str(options[key]))}"
            )

    safe_selected = md_escape(
        selected_option
    )

    safe_correct = md_escape(
        correct_option
    )

    safe_total = md_escape(
        str(len(wrong_questions))
    )

    has_next = len(wrong_questions) > 1

    await query.message.reply_text(
        f"📖 *Wrong Answer Review*\n\n"
        f"Question *1* of *{safe_total}*\n\n"
        f"{question_text}\n\n"
        f"{chr(10).join(option_lines)}\n\n"
        f"❌ Your Answer: "
        f"*{safe_selected}*\n"
        f"✅ Correct Answer: "
        f"*{safe_correct}*",
        parse_mode="MarkdownV2",
        reply_markup=make_wp_review_keyboard(
            has_next=has_next,
        ),
    )

# --------------------------------------
# WAEC Review Next Handler
# -------------------------------------
async def wp_review_next_handler(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    query = update.callback_query

    if not query:
        return

    await query.answer()

    wrong_questions = context.user_data.get(
        "wp_wrong_questions",
        [],
    )

    if not wrong_questions:
        return await query.message.reply_text(
            "⚠️ No wrong answers found\\.",
            parse_mode="MarkdownV2",
        )

    current_review_index = int(
        context.user_data.get(
            "wp_review_index",
            0,
        )
    )

    next_review_index = (
        current_review_index + 1
    )

    if next_review_index >= len(
        wrong_questions
    ):
        return await query.message.reply_text(
            "✅ You have reviewed all your wrong answers\\.",
            parse_mode="MarkdownV2",
        )

    context.user_data[
        "wp_review_index"
    ] = next_review_index

    context.user_data[
        "wp_review_details_opened"
    ] = False

    review_item = wrong_questions[
        next_review_index
    ]

    question = review_item[
        "question"
    ]

    selected_option = review_item[
        "selected_option"
    ]

    correct_option = review_item[
        "correct_option"
    ]

    context.user_data[
        "wp_review_question"
    ] = question

    question_text = md_escape(
        str(
            question.get(
                "question",
                "Question unavailable.",
            )
        )
    )

    options = question.get(
        "options",
        {},
    )

    option_lines = []

    for key in ["A", "B", "C", "D", "E"]:

        if key in options:

            option_lines.append(
                f"{key}\\. "
                f"{md_escape(str(options[key]))}"
            )

    safe_selected = md_escape(
        selected_option
    )

    safe_correct = md_escape(
        correct_option
    )

    safe_position = md_escape(
        str(next_review_index + 1)
    )

    safe_total = md_escape(
        str(len(wrong_questions))
    )

    has_next = (
        next_review_index
        < len(wrong_questions) - 1
    )

    await query.message.reply_text(
        f"📖 *Wrong Answer Review*\n\n"
        f"Question *{safe_position}* "
        f"of *{safe_total}*\n\n"
        f"{question_text}\n\n"
        f"{chr(10).join(option_lines)}\n\n"
        f"❌ Your Answer: "
        f"*{safe_selected}*\n"
        f"✅ Correct Answer: "
        f"*{safe_correct}*",
        parse_mode="MarkdownV2",
        reply_markup=make_wp_review_keyboard(
            has_next=has_next,
        ),
    )

# ------------------------------
# waec Next Handler
# -----------------------------
async def waec_next_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query

    if not query:
        return

    try:
        await query.answer()

    except Exception:
        return

    # ------------------------------------
    # Extract question order from callback
    # ------------------------------------
    try:
        _, callback_order_str = query.data.split("::", 1)

        callback_order = int(callback_order_str)

    except Exception:

        return await query.message.reply_text(
            "⚠️ Invalid navigation request\\.",
            parse_mode="MarkdownV2",
        )

    # ------------------------------------
    # Determine expected question order
    # ------------------------------------
    expected_order = (
        int(
            context.user_data.get(
                "wp_current_index",
                0,
            )
        )
        + 1
    )

    # ------------------------------------
    # Reject stale Next buttons
    # ------------------------------------
    if callback_order != expected_order:

        return await query.answer(
            "⚠️ This Next button has expired.",
            show_alert=True,
        )

    # ------------------------------------
    # Advance normally
    # ------------------------------------
    try:
        await query.edit_message_reply_markup(
            reply_markup=None,
        )
    except Exception:
        pass

    context.user_data[
        "wp_details_opened"
    ] = False

    context.user_data[
        "wp_current_index"
    ] = expected_order

    await send_current_waec_question(
        update,
        context,
    )


# ------------------------------
# waec End Session Handler
# ------------------------------
async def waec_end_session_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not query:
        return

    await query.answer()

    session_id = context.user_data.get("wp_session_id")
    session_mode = context.user_data.get("wp_session_mode")

    if session_mode == "mock_by_subject" and session_id:
        await clear_wp_passage_message(
            chat_id=query.message.chat_id,
            context=context,
        )
        await complete_waec_session(int(session_id))

    await clear_waec_session_state(context)

    from handlers.core import go_start_callback
    await go_start_callback(update, context)

# =============================
# Back to mode
# =============================
async def waec_back_mode_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not query:
        return

    await query.answer()

    subject_code = query.data.replace("wp_back_mode_", "", 1)
    subject = get_waec_subject_by_code(subject_code)

    context.user_data["wp_subject_code"] = subject_code
    context.user_data["wp_mode"] = None
    context.user_data["wp_topic_id"] = None

    safe_subject_name = md_escape(str(subject["name"]))

    await query.message.reply_text(
        f"📘 *You selected:* {safe_subject_name}\n\n"
        "How would you like to practice\\?",
        parse_mode="MarkdownV2",
        reply_markup=make_waec_mode_keyboard(subject_code),
    )

# --------------------------------------
# waec Use Paid Handler
# -------------------------------------
async def waec_use_paid_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not query:
        return

    await query.answer()

    user_id = update.effective_user.id
    paid_credits = await get_waec_paid_question_credits(user_id)

    if paid_credits <= 0:
        return await query.message.reply_text(
            "⚠️ You do not have any paid waec question credits yet\\.\n\nPlease buy a question pack first\\.",
            parse_mode="MarkdownV2",
        )

    safe_paid_credits = md_escape(str(paid_credits))

    await query.message.reply_text(
        f"💳 *Use Paid Credits*\n\n"
        f"You currently have *{safe_paid_credits} paid question credits*\\.\n\n"
        "How many questions do you want to answer in this session\\?",
        parse_mode="MarkdownV2",
        reply_markup=make_paid_session_count_keyboard(),
    )


# ----------------------------------
# waec Paid Count Handler
# ----------------------------------
async def waec_paid_count_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not query:
        return

    await query.answer()

    try:
        requested_count = int(query.data.replace("wp_paidcount_", "", 1))
    except Exception:
        return await query.message.reply_text(
            "⚠️ Invalid paid session size\\.",
            parse_mode="MarkdownV2",
        )

    user_id = update.effective_user.id
    subject_code = context.user_data.get("wp_subject_code")
    topic_id = context.user_data.get("wp_topic_id")

    if not subject_code or not topic_id:
        return await query.message.reply_text(
            "⚠️ Topic session data missing\\. Please choose your subject and topic again\\.",
            parse_mode="MarkdownV2",
        )

    paid_credits = await get_waec_paid_question_credits(user_id)
    if paid_credits <= 0:
        return await query.message.reply_text(
            "⚠️ You do not have enough paid waec credits\\.\n\nPlease buy a question pack first\\.",
            parse_mode="MarkdownV2",
        )

    actual_count = min(requested_count, paid_credits)

    seen_question_ids = await get_seen_question_ids_for_topic(
        user_id=user_id,
        subject_code=subject_code,
        topic_id=topic_id,
    )

    batch = prepare_waec_topic_question_batch(
        subject_code=subject_code,
        topic_id=topic_id,
        requested_count=actual_count,
        seen_question_ids=seen_question_ids,
    )

    if batch["cycle_reset"]:
        await reset_topic_history(user_id, subject_code, topic_id)

    selected_questions = batch["selected_questions"]
    selected_question_ids = batch["selected_question_ids"]

    if not selected_questions:
        return await query.message.reply_text(
            "⚠️ No active questions found for this topic yet\\.",
            parse_mode="MarkdownV2",
        )

    session_id = await create_waec_session(
        user_id=user_id,
        subject_code=subject_code,
        topic_id=topic_id,
        question_target=len(selected_questions),
        mode="topic_practice",
    )

    context.user_data["wp_session_id"] = session_id
    context.user_data["wp_session_mode"] = "paid_session"
    context.user_data["wp_question_batch"] = selected_questions
    context.user_data["wp_question_ids"] = selected_question_ids
    context.user_data["wp_current_index"] = 0
    context.user_data["wp_session_target"] = len(selected_questions)
    context.user_data["wp_correct_count"] = 0
    context.user_data["wp_wrong_count"] = 0
    context.user_data["wp_wrong_questions"] = []
    context.user_data["wp_current_question"] = None
    context.user_data["wp_answered_current"] = False
    context.user_data["wp_served_question_ids"] = []
    context.user_data["wp_shown_passages"] = []
    context.user_data["wp_last_passage"] = None
    context.user_data["wp_last_passage_id_shown"] = ""
    context.user_data["wp_active_passage_message_id"] = None

    topic = next((t for t in get_waec_subject_topics(subject_code) if t["id"] == topic_id), None)
    topic_title = topic["title"] if topic else topic_id

    subject = get_waec_subject_by_code(subject_code)
    subject_name = subject["name"] if subject else subject_code

    safe_subject_name = md_escape(str(subject_name))
    safe_topic_title = md_escape(str(topic_title))
    safe_question_count = md_escape(str(len(selected_questions)))
    safe_requested_count = md_escape(str(requested_count))
    safe_paid_credits = md_escape(str(paid_credits))

    reset_note = (
        "\n♻️ Topic cycle reset because you already exhausted this topic before\\."
        if batch["cycle_reset"]
        else ""
    )

    adjusted_note = ""
    if actual_count < requested_count:
        adjusted_note = (
            f"\nℹ️ You requested *{safe_requested_count}*, but you currently have "
            f"*{safe_paid_credits}* paid credits available\\."
        )

    await query.message.reply_text(
        f"✅ *Paid Session Started*\n\n"
        f"📘 Subject: *{safe_subject_name}*\n"
        f"🧪 Topic: *{safe_topic_title}*\n"
        f"📚 Questions in this session: *{safe_question_count}*"
        f"{adjusted_note}"
        f"{reset_note}\n\n"
        "Tap below to start Question 1\\.",
        parse_mode="MarkdownV2",
        reply_markup=InlineKeyboardMarkup(
            [
                [InlineKeyboardButton("▶ Start Questions", callback_data="wp_serve_first")],
                [InlineKeyboardButton("🏠 Back to Main Menu", callback_data="menu:main")],
            ]
        ),
    )


async def waec_mock_start_paid_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not query:
        return

    await query.answer()

    tg = update.effective_user
    user_id = tg.id

    subject_code = context.user_data.get("wp_subject_code")
    if not subject_code:
        return await query.message.reply_text(
            "⚠️ Subject session data missing\\. Please choose your subject again\\.",
            parse_mode="MarkdownV2",
        )

    subject = get_waec_subject_by_code(subject_code)
    if not subject:
        return await query.message.reply_text(
            "⚠️ Subject not found\\.",
            parse_mode="MarkdownV2",
        )

    available_sessions = await get_waec_mock_sessions_available(user_id)
    if available_sessions < 1:
        safe_available = md_escape(str(available_sessions))
        return await query.message.reply_text(
            f"⚠️ You do not have any mock sessions available\\.\n\n"
            f"🎟 Available mock sessions: *{safe_available}*\n\n"
            "Please buy a mock session first\\.",
            parse_mode="MarkdownV2",
        )

    deducted = await deduct_one_waec_mock_session(user_id)
    if not deducted:
        return await query.message.reply_text(
            "⚠️ Could not reserve your mock session right now\\. Please try again\\.",
            parse_mode="MarkdownV2",
        )

    question_target = get_waec_mock_question_count(subject_code)

    session_id = await create_waec_mock_session(
        user_id=user_id,
        subject_code=subject_code,
        question_target=question_target,
    )

    paper_info = await create_waec_subject_mock_paper_if_needed(
        user_id=user_id,
        session_id=session_id,
        subject_code=subject_code,
    )

    paper_rows = paper_info.get("paper_rows") or []
    batch = build_waec_batch_from_paper_rows(paper_rows)

    if not batch:
        return await query.message.reply_text(
            "⚠️ No active questions could be prepared for this mock paper yet\\.",
            parse_mode="MarkdownV2",
        )

    session_row = await get_waec_session_by_id(session_id)
    exam_ends_at = (session_row or {}).get("exam_ends_at")

    context.user_data["wp_session_id"] = session_id
    context.user_data["wp_session_mode"] = "mock_by_subject"
    context.user_data["wp_mode"] = "mock_by_subject"
    context.user_data["wp_topic_id"] = None
    context.user_data["wp_question_batch"] = batch
    context.user_data["wp_question_ids"] = [str(q.get("id")) for q in batch if q.get("id")]
    context.user_data["wp_current_index"] = 0
    context.user_data["wp_session_target"] = len(batch)
    context.user_data["wp_correct_count"] = 0
    context.user_data["wp_wrong_count"] = 0
    context.user_data["wp_wrong_questions"] = []
    context.user_data["wp_current_question"] = None
    context.user_data["wp_answered_current"] = False
    context.user_data["wp_served_question_ids"] = []
    context.user_data["wp_shown_passages"] = []
    context.user_data["wp_last_passage"] = None
    context.user_data["wp_last_passage_id_shown"] = ""
    context.user_data["wp_active_passage_message_id"] = None

    safe_subject_name = md_escape(str(subject["name"]))
    safe_question_count = md_escape(str(len(batch)))
    safe_duration = md_escape(str(format_waec_mock_time_remaining(exam_ends_at)))

    reset_note = (
        "\n♻️ Subject cycle reset because you already exhausted the unseen pool before\\."
        if paper_info.get("cycle_reset")
        else ""
    )

    await query.message.reply_text(
        f"📝 *Subject Mock Started*\n\n"
        f"📘 Subject: *{safe_subject_name}*\n"
        f"📚 Questions: *{safe_question_count}*\n"
        f"⏱ Time Allowed: *{safe_duration}*"
        f"{reset_note}\n\n"
        "Tap below to start Question 1\\.",
        parse_mode="MarkdownV2",
        reply_markup=InlineKeyboardMarkup(
            [
                [InlineKeyboardButton("▶ Start Mock", callback_data="wp_serve_first")],
                [InlineKeyboardButton("🏠 End Mock", callback_data="wp_end_session")],
            ]
        ),
    )


async def waec_mock_resume_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not query:
        return

    await query.answer()

    tg = update.effective_user
    user_id = tg.id
    subject_code = context.user_data.get("wp_subject_code")

    if not subject_code:
        return await query.message.reply_text(
            "⚠️ Subject session data missing\\. Please choose your subject again\\.",
            parse_mode="MarkdownV2",
        )

    active_session = await get_latest_active_waec_mock_session_for_user(
        user_id=user_id,
        subject_code=subject_code,
    )

    if not active_session:
        return await query.message.reply_text(
            "⚠️ No active subject mock was found for this subject\\.",
            parse_mode="MarkdownV2",
        )

    session_id = int(active_session["id"])

    if is_waec_mock_time_expired(active_session.get("exam_ends_at")):
        await complete_waec_session(session_id)

        total = int(active_session.get("question_target") or 0)
        correct_count = int(active_session.get("correct_count") or 0)
        wrong_count = int(active_session.get("wrong_count") or 0)
        score_100 = calculate_waec_score_over_100(correct_count, total)
        grade = get_waec_grade_from_score(score_100)

        safe_total = md_escape(str(total))
        safe_correct = md_escape(str(correct_count))
        safe_wrong = md_escape(str(wrong_count))
        safe_score_100 = md_escape(str(score_100))
        safe_grade = md_escape(grade)

        return await query.message.reply_text(
            f"⏰ *Mock time is up\\.*\n\n"
            f"📚 Total Questions: *{safe_total}*\n"
            f"✅ Correct: *{safe_correct}*\n"
            f"❌ Wrong: *{safe_wrong}*\n"
            f"💯 Score: *{safe_score_100}/100*\n"
            f"🏅 Grade: *{safe_grade}*\n\n"
            "This subject mock has ended\\.",
            parse_mode="MarkdownV2",
        )

    paper_rows = await get_waec_session_paper(session_id)
    batch = build_waec_batch_from_paper_rows(paper_rows)

    if not batch:
        return await query.message.reply_text(
            "⚠️ Could not reload your saved mock paper\\.",
            parse_mode="MarkdownV2",
        )

    current_index = int(active_session.get("current_question_index") or 0)

    already_served_ids = []
    for i, row in enumerate(paper_rows):
        if i <= current_index:
            qid = row.get("question_id")
            if qid:
                already_served_ids.append(str(qid))

    context.user_data["wp_session_id"] = session_id
    context.user_data["wp_session_mode"] = "mock_by_subject"
    context.user_data["wp_mode"] = "mock_by_subject"
    context.user_data["wp_question_batch"] = batch
    context.user_data["wp_question_ids"] = [str(q.get("id")) for q in batch if q.get("id")]
    context.user_data["wp_current_index"] = current_index
    context.user_data["wp_session_target"] = len(batch)
    context.user_data["wp_correct_count"] = int(active_session.get("correct_count") or 0)
    context.user_data["wp_wrong_count"] = int(active_session.get("wrong_count") or 0)
    context.user_data["wp_current_question"] = None
    context.user_data["wp_answered_current"] = False
    context.user_data["wp_served_question_ids"] = already_served_ids
    context.user_data["wp_shown_passages"] = []
    context.user_data["wp_last_passage"] = None
    context.user_data["wp_last_passage_id_shown"] = ""
    context.user_data["wp_active_passage_message_id"] = None

    await send_current_waec_question(update, context)


# =============================
# Register handlers
# =============================
def register_handlers(application):
    application.add_handler(CommandHandler("waecpractice", waecpractice_handler))
    application.add_handler(CallbackQueryHandler(waecpractice_handler, pattern=r"^waecpractice$"))
    application.add_handler(CallbackQueryHandler(waec_subject_handler, pattern=r"^wp_subj_"))
    application.add_handler(CallbackQueryHandler(waec_mode_handler, pattern=r"^wp_mode_"))

    application.add_handler(CallbackQueryHandler(waec_mock_start_paid_handler, pattern=r"^wp_mock_start_paid$"))
    application.add_handler(CallbackQueryHandler(waec_mock_resume_handler, pattern=r"^wp_mock_resume$"))

    application.add_handler(CallbackQueryHandler(waec_topic_page_handler, pattern=r"^wp_topicpage_"))
    application.add_handler(CallbackQueryHandler(waec_topic_handler, pattern=r"^wp_topic::"))
    application.add_handler(CallbackQueryHandler(waec_back_mode_handler, pattern=r"^wp_back_mode_"))
    application.add_handler(CallbackQueryHandler(waec_start_free_handler, pattern=r"^wp_start_free$"))
    application.add_handler(CallbackQueryHandler(waec_use_paid_handler, pattern=r"^wp_use_paid$"))
    application.add_handler(CallbackQueryHandler(waec_paid_count_handler, pattern=r"^wp_paidcount_"))
    application.add_handler(CallbackQueryHandler(waec_buy_pack_handler, pattern=r"^wp_buy_"))
    application.add_handler(CallbackQueryHandler(waec_mock_buy_session_handler, pattern=r"^wp_mock_buy_"))
    application.add_handler(CallbackQueryHandler(waec_serve_first_handler, pattern=r"^wp_serve_first$"))
    application.add_handler(CallbackQueryHandler(wp_review_wrong_handler, pattern=r"^wp_review_wrong$"))
    application.add_handler(CallbackQueryHandler(wp_review_next_handler, pattern=r"^wp_review_next$"))
    application.add_handler(CallbackQueryHandler(wp_review_details_handler, pattern=r"^wp_review_details$"))
    application.add_handler(CallbackQueryHandler(waec_end_session_handler, pattern=r"^wp_end_session$"))
    application.add_handler(CallbackQueryHandler(waec_answer_handler, pattern=r"^wp_ans::"))
    application.add_handler(CallbackQueryHandler(waec_answer_details_handler, pattern=r"^wp_details::"))
    application.add_handler(CallbackQueryHandler(waec_next_handler, pattern=r"^wp_next::"))



from types import SimpleNamespace

import pytest

import handlers.jambpractice as jambpractice


class FakeResult:
    def __init__(self, row=None, first_value=None, rowcount=1):
        self.row = row
        self.first_value = first_value
        self.rowcount = rowcount

    def mappings(self):
        return self

    def first(self):
        return self.row if self.row is not None else self.first_value


class FakeTransaction:
    def __init__(self):
        self.committed = False
        self.rolled_back = False

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        if exc_type is None:
            self.committed = True
        else:
            self.rolled_back = True
        return False


class FakeSession:
    def __init__(self, results):
        self.results = iter(results)
        self.calls = []
        self.transaction = FakeTransaction()

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    def begin(self):
        return self.transaction

    async def execute(self, statement, params=None):
        self.calls.append((str(statement), params or {}))
        result = next(self.results)

        if isinstance(result, Exception):
            raise result

        return result


def install_fake_session(monkeypatch, results):
    fake_session = FakeSession(results)
    monkeypatch.setattr(
        jambpractice,
        "get_async_session",
        lambda: fake_session,
    )
    return fake_session


def answer_args(**overrides):
    args = {
        "session_id": 150,
        "user_id": 7,
        "subject_code": "PHY",
        "topic_id": "PHY_01",
        "question_id": "phy_01_q037",
        "selected_option": "A",
        "correct_option": "A",
        "is_correct": True,
    }
    args.update(overrides)
    return args


@pytest.mark.asyncio
async def test_new_answer_records_attempt_and_increments_score(monkeypatch):
    fake = install_fake_session(
        monkeypatch,
        [
            FakeResult(row={"user_id": 7, "status": "active"}),
            FakeResult(first_value=None),
            FakeResult(),
            FakeResult(),
        ],
    )

    result = await jambpractice.record_jamb_answer(**answer_args())

    assert result == "recorded"
    assert len(fake.calls) == 4
    assert "INSERT INTO jamb_attempts" in fake.calls[2][0]
    assert "correct_count = correct_count + 1" in fake.calls[3][0]
    assert fake.transaction.committed is True
    assert fake.transaction.rolled_back is False


@pytest.mark.asyncio
async def test_duplicate_answer_does_not_insert_or_increment_score(monkeypatch):
    fake = install_fake_session(
        monkeypatch,
        [
            FakeResult(row={"user_id": 7, "status": "active"}),
            FakeResult(first_value=(1,)),
        ],
    )

    result = await jambpractice.record_jamb_answer(**answer_args())

    assert result == "duplicate"
    assert len(fake.calls) == 2
    assert fake.transaction.committed is True
    assert not any(
        "INSERT INTO jamb_attempts" in sql
        for sql, _ in fake.calls
    )
    assert not any(
        "correct_count = correct_count + 1" in sql
        or "wrong_count = wrong_count + 1" in sql
        for sql, _ in fake.calls
    )


@pytest.mark.asyncio
async def test_invalid_session_owner_is_rejected(monkeypatch):
    fake = install_fake_session(
        monkeypatch,
        [
            FakeResult(row={"user_id": 99, "status": "active"}),
        ],
    )

    result = await jambpractice.record_jamb_answer(**answer_args())

    assert result == "invalid_session"
    assert len(fake.calls) == 1
    assert fake.transaction.committed is True


@pytest.mark.asyncio
async def test_completed_session_is_rejected(monkeypatch):
    fake = install_fake_session(
        monkeypatch,
        [
            FakeResult(row={"user_id": 7, "status": "completed"}),
        ],
    )

    result = await jambpractice.record_jamb_answer(**answer_args())

    assert result == "invalid_session"
    assert len(fake.calls) == 1


@pytest.mark.asyncio
async def test_mock_utme_updates_exact_question_and_score(monkeypatch):
    fake = install_fake_session(
        monkeypatch,
        [
            FakeResult(row={"user_id": 7, "status": "active"}),
            FakeResult(first_value=None),
            FakeResult(),
            FakeResult(rowcount=1),
            FakeResult(),
        ],
    )

    result = await jambpractice.record_jamb_answer(
        **answer_args(session_mode="mock_utme", question_order=3)
    )

    assert result == "recorded"
    assert len(fake.calls) == 5

    paper_sql, paper_params = fake.calls[3]
    assert "UPDATE jamb_session_questions" in paper_sql
    assert "question_order = :question_order" in paper_sql
    assert "question_id = :question_id" in paper_sql
    assert paper_params["question_order"] == 3
    assert paper_params["question_id"] == "phy_01_q037"

    assert "correct_count = correct_count + 1" in fake.calls[4][0]
    assert fake.transaction.committed is True


@pytest.mark.asyncio
async def test_database_failure_rolls_back_transaction(monkeypatch):
    fake = install_fake_session(
        monkeypatch,
        [
            FakeResult(row={"user_id": 7, "status": "active"}),
            FakeResult(first_value=None),
            FakeResult(),
            RuntimeError("Simulated database failure"),
        ],
    )

    with pytest.raises(RuntimeError, match="Simulated database failure"):
        await jambpractice.record_jamb_answer(**answer_args())

    assert fake.transaction.rolled_back is True
    assert fake.transaction.committed is False

from unittest.mock import AsyncMock


def make_handler_test_context():
    existing_wrong_question = {"question": "previous"}
    user_data = {
        "jp_answered_current": False,
        "jp_current_question": {
            "id": "phy_01_q037",
            "answer": "A",
            "topic_id": "PHY_01",
            "options": {"A": "Option A", "B": "Option B"},
        },
        "jp_session_id": 150,
        "jp_session_mode": "topic_practice",
        "jp_subject_code": "PHY",
        "jp_topic_id": "PHY_01",
        "jp_current_index": 0,
        "jp_correct_count": 2,
        "jp_wrong_count": 1,
        "jp_wrong_questions": [existing_wrong_question],
    }

    query = SimpleNamespace(
        data="jamb_answer::1::B",
        from_user=SimpleNamespace(id=7),
        answer=AsyncMock(),
        message=SimpleNamespace(reply_text=AsyncMock()),
    )

    update = SimpleNamespace(
        callback_query=query,
        effective_user=SimpleNamespace(id=7),
    )

    context = SimpleNamespace(user_data=user_data)

    return update, context, existing_wrong_question


@pytest.mark.asyncio
async def test_duplicate_handler_response_does_not_change_local_counters(monkeypatch):
    update, context, existing_wrong = make_handler_test_context()

    record_mock = AsyncMock(return_value="duplicate")
    keyboard_mock = lambda **kwargs: "after_answer_keyboard"

    monkeypatch.setattr(
        jambpractice,
        "record_jamb_answer",
        record_mock,
    )
    monkeypatch.setattr(
        jambpractice,
        "make_after_answer_keyboard",
        keyboard_mock,
    )

    await jambpractice.jamb_answer_handler(update, context)

    assert context.user_data["jp_correct_count"] == 2
    assert context.user_data["jp_wrong_count"] == 1
    assert context.user_data["jp_wrong_questions"] == [existing_wrong]

    assert "jp_last_selected_option" not in context.user_data
    assert "jp_last_correct_option" not in context.user_data
    assert "jp_last_answered_question" not in context.user_data

    update.callback_query.message.reply_text.assert_awaited_once()
    record_mock.assert_awaited_once()


@pytest.mark.asyncio
async def test_invalid_session_handler_response_does_not_change_local_counters(monkeypatch):
    update, context, existing_wrong = make_handler_test_context()

    record_mock = AsyncMock(return_value="invalid_session")

    monkeypatch.setattr(
        jambpractice,
        "record_jamb_answer",
        record_mock,
    )

    await jambpractice.jamb_answer_handler(update, context)

    assert context.user_data["jp_correct_count"] == 2
    assert context.user_data["jp_wrong_count"] == 1
    assert context.user_data["jp_wrong_questions"] == [existing_wrong]

    assert "jp_last_selected_option" not in context.user_data
    assert "jp_last_correct_option" not in context.user_data
    assert "jp_last_answered_question" not in context.user_data

    update.callback_query.message.reply_text.assert_awaited_once()
    record_mock.assert_awaited_once()


@pytest.mark.asyncio
async def test_wrong_answer_increments_wrong_count(monkeypatch):
    fake = install_fake_session(
        monkeypatch,
        [
            FakeResult(row={"user_id": 7, "status": "active"}),
            FakeResult(first_value=None),
            FakeResult(),
            FakeResult(),
        ],
    )

    result = await jambpractice.record_jamb_answer(
        **answer_args(
            selected_option="B",
            correct_option="A",
            is_correct=False,
        )
    )

    assert result == "recorded"
    assert "wrong_count = wrong_count + 1" in fake.calls[3][0]
    assert "correct_count = correct_count + 1" not in fake.calls[3][0]
    assert fake.transaction.committed is True


@pytest.mark.asyncio
async def test_missing_mock_utme_question_rolls_back_transaction(monkeypatch):
    fake = install_fake_session(
        monkeypatch,
        [
            FakeResult(row={"user_id": 7, "status": "active"}),
            FakeResult(first_value=None),
            FakeResult(),
            FakeResult(rowcount=0),
        ],
    )

    with pytest.raises(
        RuntimeError,
        match="Mock UTME session question was not found",
    ):
        await jambpractice.record_jamb_answer(
            **answer_args(session_mode="mock_utme", question_order=3)
        )

    assert fake.transaction.rolled_back is True
    assert fake.transaction.committed is False

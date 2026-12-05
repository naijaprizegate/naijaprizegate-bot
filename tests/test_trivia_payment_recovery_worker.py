import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace

import pytest

from services import trivia_payment_recovery_worker as worker


class FakeResult:
    def __init__(self, row=None, rowcount=1):
        self.row = row
        self.rowcount = rowcount

    def scalar_one_or_none(self):
        return self.row


class FakeSession:
    def __init__(self, rows, final_update_rowcount=1):
        self.rows = list(rows)
        self.final_update_rowcount = final_update_rowcount
        self.statements = []
        self.committed = False
        self.rolled_back = False

    @asynccontextmanager
    async def begin(self):
        try:
            yield
        except Exception:
            self.rolled_back = True
            raise
        else:
            self.committed = True

    async def execute(self, statement):
        self.statements.append(statement)

        if getattr(statement, "is_update", False):
            return FakeResult(rowcount=self.final_update_rowcount)

        if not self.rows:
            raise AssertionError("Unexpected database query")

        return FakeResult(row=self.rows.pop(0))


def make_test_objects():
    lease = datetime.now(timezone.utc) + timedelta(minutes=5)

    job = SimpleNamespace(
        id="test-job-001",
        recovery_status="processing",
        lease_expires_at=lease,
        local_payment_source="payments",
        provider="flutterwave",
        payment_reference="TRIVIA-TEST-001",
        provider_transaction_id=None,
        attempt_count=1,
        next_attempt_at=None,
        last_attempt_at=None,
        verified_amount=None,
        verified_currency=None,
        recovered_at=None,
        last_error=None,
        updated_at=None,
    )

    payment = SimpleNamespace(
        tx_ref="TRIVIA-TEST-001",
        payment_provider="FLUTTERWAVE",
        payment_type_code="TRIVIA_PLAY",
        status="PENDING",
        credited_at=None,
        gateway_transaction_id=None,
        amount=Decimal("500"),
        currency="NGN",
        user_id="test-user-001",
        tg_id=12345,
    )

    user = SimpleNamespace(
        id="test-user-001",
        tg_id=12345,
        username="test_user",
    )

    claimed_job = {
        "id": job.id,
        "payment_reference": job.payment_reference,
        "lease_expires_at": lease,
    }

    return job, payment, user, claimed_job


def install_provider_mocks(monkeypatch, payment):
    async def fake_verify(reference):
        assert reference == "TRIVIA-TEST-001"
        return {
            "status": "successful",
            "tx_ref": "TRIVIA-TEST-001",
            "flw_tx_id": "FLW-TEST-001",
            "amount": Decimal("500"),
            "currency": "NGN",
        }

    async def fake_finalize(*args, **kwargs):
        return True, payment, 3

    monkeypatch.setattr(worker, "verify_payment", fake_verify)
    monkeypatch.setattr(
        worker,
        "finalize_trivia_payment",
        fake_finalize,
    )


def test_valid_lease_completes_recovery(monkeypatch):
    job, payment, user, claimed_job = make_test_objects()
    install_provider_mocks(monkeypatch, payment)

    session = FakeSession([job, payment, user])

    result = asyncio.run(
        worker.process_trivia_recovery_job(session, claimed_job)
    )

    assert result == "recovered"
    assert session.committed is True
    assert session.rolled_back is False
    assert len(session.statements) == 4


def test_stale_lease_prevents_recovery(monkeypatch):
    job, payment, user, claimed_job = make_test_objects()
    install_provider_mocks(monkeypatch, payment)

    session = FakeSession([None])

    result = asyncio.run(
        worker.process_trivia_recovery_job(session, claimed_job)
    )

    assert result == "stale_lease"
    assert session.committed is True
    assert session.rolled_back is False
    assert len(session.statements) == 1


def test_zero_row_final_update_raises_and_rolls_back(monkeypatch):
    job, payment, user, claimed_job = make_test_objects()
    install_provider_mocks(monkeypatch, payment)

    session = FakeSession(
        [job, payment, user],
        final_update_rowcount=0,
    )

    with pytest.raises(RuntimeError, match="lease expired or was reclaimed"):
        asyncio.run(
            worker.process_trivia_recovery_job(session, claimed_job)
        )

    assert session.rolled_back is True
    assert session.committed is False
    assert len(session.statements) == 4

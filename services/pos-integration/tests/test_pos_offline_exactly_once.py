"""
POS offline / idempotency exactly-once test matrix (round 15).

Executable without external infrastructure: uses a temporary SQLite database
and stubs for hardware/optional deps (serial, qrcode, aioredis, pandas).

Covers:
  1. Duplicate offline enqueue is idempotent (no double-queue)
  2. claim_batch moves rows to 'processing' and a second drainer claims nothing
     (multi-pod double-processing guard; on Postgres enforced by SKIP LOCKED,
      here verified at the status-transition level)
  3. Failed sync attempts requeue the row, then permanently fail at the cap
  4. Stale 'processing' rows (crashed drainer / pod kill) are recovered
  5. Idempotency claim lifecycle: proceed -> in_progress(409) -> completed(replay)
     and failed-claim retry renewal
  6. End-to-end: process_payment twice with the same idempotency key yields the
     same transaction and exactly ONE row in pos_transactions (exactly-once)
  7. Circuit breaker opens at threshold and fires its persistence hook

Run:  python3 -m pytest services/pos-integration/tests/ -v
"""

import asyncio
import os
import sys
import tempfile
import types
from datetime import datetime, timedelta
from pathlib import Path

import pytest

# --- Stub optional/hardware deps before importing the service module --------
def _stub(name, **attrs):
    mod = types.ModuleType(name)
    for k, v in attrs.items():
        setattr(mod, k, v)
    sys.modules[name] = mod


if "pandas" not in sys.modules:
    _stub("pandas")
if "serial" not in sys.modules:
    _stub("serial")
if "qrcode" not in sys.modules:
    _stub("qrcode")
if "aioredis" not in sys.modules:
    async def _no_redis(*a, **k):
        raise RuntimeError("redis stubbed in tests")
    _stub("aioredis", from_url=_no_redis)

# --- Point the service at a throwaway SQLite DB before import ---------------
# Set POS_TEST_EXTERNAL_DB=1 and provide DATABASE_URL to run against a real
# Postgres (verifies the FOR UPDATE SKIP LOCKED path end-to-end).
if os.environ.get("POS_TEST_EXTERNAL_DB") != "1":
    _TMP_DB = os.path.join(tempfile.mkdtemp(prefix="pos_test_"), "test.db")
    os.environ["DATABASE_URL"] = f"sqlite:///{_TMP_DB}"
os.environ["SCORING_MODE"] = "disabled"

SERVICE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(SERVICE_DIR))

import pos_service  # noqa: E402
from pos_service import (  # noqa: E402
    OfflineTransactionQueue,
    OfflineQueuedPayment,
    IdempotencyRecord,
    POSTransaction,
    PaymentRequest,
    PaymentMethod,
    TransactionStatus,
    POSIntegrationService,
    SessionLocal,
)


@pytest.fixture(autouse=True)
def _clean_tables():
    db = SessionLocal()
    try:
        db.query(OfflineQueuedPayment).delete()
        db.query(IdempotencyRecord).delete()
        db.query(POSTransaction).delete()
        db.commit()
    finally:
        db.close()
    yield


# ---------------------------------------------------------------------------
# 1. Idempotent enqueue
# ---------------------------------------------------------------------------
def test_enqueue_duplicate_reference_is_idempotent():
    q = OfflineTransactionQueue()
    payment = {
        "amount": 5000.0,
        "currency": "NGN",
        "payment_method": "cash",
        "merchant_id": "m-1",
        "terminal_id": "t-1",
        "transaction_reference": "TEST-DUP-001",
        "idempotency_key": "TEST-DUP-001",
    }
    first = q.enqueue(payment)
    second = q.enqueue(payment)
    assert first["duplicate"] is False
    assert second["duplicate"] is True

    db = SessionLocal()
    try:
        count = db.query(OfflineQueuedPayment).filter(
            OfflineQueuedPayment.transaction_reference == "TEST-DUP-001"
        ).count()
    finally:
        db.close()
    assert count == 1, f"duplicate enqueue created {count} rows"


# ---------------------------------------------------------------------------
# 2. Claim batch excludes double-processing
# ---------------------------------------------------------------------------
def test_claim_batch_prevents_double_processing():
    q = OfflineTransactionQueue()
    for i in range(3):
        q.enqueue({
            "amount": 100.0 * (i + 1),
            "currency": "NGN",
            "payment_method": "cash",
            "merchant_id": "m-1",
            "terminal_id": "t-1",
            "transaction_reference": f"TEST-CLAIM-{i:03d}",
        })

    batch1 = q.claim_batch(limit=50)
    assert len(batch1) == 3
    assert all(e["status"] == "processing" for e in batch1)

    # A second drainer (other pod) must see nothing claimable
    batch2 = q.claim_batch(limit=50)
    assert batch2 == [], "second drainer claimed rows already being processed"

    for e in batch1:
        q.mark_synced(e["id"])
    assert q.pending_count == 0


# ---------------------------------------------------------------------------
# 3. Failure requeue + permanent failure cap
# ---------------------------------------------------------------------------
def test_mark_failed_requeues_then_permanent():
    q = OfflineTransactionQueue()
    q.enqueue({
        "amount": 250.0, "currency": "NGN", "payment_method": "cash",
        "merchant_id": "m-1", "terminal_id": "t-1",
        "transaction_reference": "TEST-FAIL-001",
    })
    claimed = q.claim_batch()
    row_id = claimed[0]["id"]

    for attempt in range(4):
        q.mark_failed(row_id, f"processor timeout attempt {attempt + 1}")
        db = SessionLocal()
        try:
            row = db.query(OfflineQueuedPayment).filter_by(id=row_id).first()
            assert row.status == "queued", "row must be released for retry after failure"
        finally:
            db.close()
        q.claim_batch()  # re-claim for the next attempt

    q.mark_failed(row_id, "fifth failure")
    db = SessionLocal()
    try:
        row = db.query(OfflineQueuedPayment).filter_by(id=row_id).first()
        assert row.status == "permanently_failed"
    finally:
        db.close()
    assert q.pending_count == 0, "permanently failed rows must leave the queue"


# ---------------------------------------------------------------------------
# 4. Stale claim recovery (crashed drainer / pod kill mid-sync)
# ---------------------------------------------------------------------------
def test_requeue_stale_recovers_crashed_drainer():
    q = OfflineTransactionQueue()
    q.enqueue({
        "amount": 999.0, "currency": "NGN", "payment_method": "cash",
        "merchant_id": "m-1", "terminal_id": "t-1",
        "transaction_reference": "TEST-STALE-001",
    })
    claimed = q.claim_batch()
    assert len(claimed) == 1

    # Simulate a drainer that died 10 minutes ago mid-processing
    db = SessionLocal()
    try:
        row = db.query(OfflineQueuedPayment).filter_by(id=claimed[0]["id"]).first()
        row.claimed_at = datetime.utcnow() - timedelta(minutes=10)
        db.commit()
    finally:
        db.close()

    recovered = q.requeue_stale(stale_minutes=5)
    assert recovered == 1
    reclaimed = q.claim_batch()
    assert len(reclaimed) == 1, "orphaned row was not recovered for another drainer"


# ---------------------------------------------------------------------------
# 5. Idempotency claim lifecycle at the edge
# ---------------------------------------------------------------------------
def test_idempotency_claim_lifecycle():
    svc = POSIntegrationService()
    key = "TEST-IDEM-LIFE-001"

    assert svc._claim_idempotency(key) == "proceed"
    assert svc._claim_idempotency(key) == "in_progress", "concurrent duplicate must be rejected"

    resp = pos_service.PaymentResponse(
        transaction_id=key, status=TransactionStatus.APPROVED,
        amount=100.0, currency="NGN", authorization_code="AUTH123",
    )
    svc._complete_idempotency(key, resp)

    assert svc._claim_idempotency(key) == "completed"
    stored = svc._get_idempotency_response(key)
    assert stored["transaction_id"] == key
    assert stored["status"] == "approved"


def test_idempotency_failed_claim_allows_retry():
    svc = POSIntegrationService()
    key = "TEST-IDEM-FAIL-001"
    assert svc._claim_idempotency(key) == "proceed"
    svc._fail_idempotency(key)
    assert svc._claim_idempotency(key) == "proceed", "failed claim must be renewable for retry"
    svc._fail_idempotency(key)  # cleanup state


# ---------------------------------------------------------------------------
# 6. End-to-end exactly-once: same key processed twice -> one transaction
# ---------------------------------------------------------------------------
def test_process_payment_duplicate_key_exactly_once():
    svc = POSIntegrationService()

    # Register the terminal directly (device registration is orthogonal to idempotency)
    db = SessionLocal()
    try:
        db.add(pos_service.MerchantTerminal(
            terminal_id="t-e2e", merchant_id="m-e2e",
            terminal_name="E2E Test Terminal", is_active=True,
        ))
        db.commit()
    finally:
        db.close()

    req = PaymentRequest(
        amount=15000.0,
        currency="NGN",
        payment_method=PaymentMethod.CASH,
        merchant_id="m-e2e",
        terminal_id="t-e2e",
        transaction_reference="TEST-E2E-0001",
        idempotency_key="TEST-E2E-0001",
    )

    first = asyncio.run(svc.process_payment(req))
    second = asyncio.run(svc.process_payment(req))  # duplicate retry / double-tap

    assert first.transaction_id == second.transaction_id
    assert second.status == TransactionStatus.APPROVED

    db = SessionLocal()
    try:
        rows = db.query(POSTransaction).filter(
            POSTransaction.transaction_id == "TEST-E2E-0001"
        ).all()
        idem_rows = db.query(IdempotencyRecord).filter(
            IdempotencyRecord.idempotency_key == "TEST-E2E-0001"
        ).all()
    finally:
        db.close()

    assert len(rows) == 1, f"exactly-once violated: {len(rows)} transaction rows for one key"
    assert len(idem_rows) == 1 and idem_rows[0].status == "completed"


def test_idempotency_validation_error_releases_claim():
    """A 4xx (e.g. unregistered terminal) must release the claim so the
    client can retry immediately instead of getting 409 for minutes."""
    from fastapi import HTTPException as FastAPIHTTPException
    svc = POSIntegrationService()
    req = PaymentRequest(
        amount=100.0, currency="NGN", payment_method=PaymentMethod.CASH,
        merchant_id="m-nope", terminal_id="t-nope",
        transaction_reference="TEST-VAL-001", idempotency_key="TEST-VAL-001",
    )
    with pytest.raises(FastAPIHTTPException) as exc_info:
        asyncio.run(svc.process_payment(req))
    assert exc_info.value.status_code == 404

    # Claim must be retryable right away
    assert svc._claim_idempotency("TEST-VAL-001") == "proceed"


# ---------------------------------------------------------------------------
# 7. Circuit breaker opens and fires persistence hook
# ---------------------------------------------------------------------------
def test_circuit_breaker_opens_and_notifies():
    cb = pos_service.CircuitBreaker("test-dep", failure_threshold=3, recovery_timeout=30.0)
    calls = []
    cb.on_state_change = lambda: calls.append(cb._state)

    cb.record_failure()
    cb.record_failure()
    assert not cb.is_open
    cb.record_failure()
    assert cb.is_open, "breaker must open at threshold"
    assert len(calls) == 3, "persistence hook must fire on every failure"

    cb.record_success()
    assert not cb.is_open
    assert calls[-1] == "closed"


def test_persist_circuit_breaker_noop_without_redis():
    svc = POSIntegrationService()
    svc.redis_client = None
    svc._persist_circuit_breaker(svc._circuit_breakers["scoring"])  # must not raise

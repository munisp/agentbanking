# POS Offline & Idempotency — Field Test Plan (Round 15)

Automated coverage (executed in CI/sandbox, all passing):
`services/pos-integration/tests/test_pos_offline_exactly_once.py` — 10 tests,
run against SQLite **and** a real embedded Postgres (verifies the
`FOR UPDATE SKIP LOCKED` claim path, including a 2-drainer concurrency race
with zero overlapping rows).

The remaining scenarios require a running stack + Android/iOS device or
emulator and must be executed in staging before claiming 10/10.

## Environment
- Staging deployment of pos-integration + Postgres + Redis
- 2+ pos-integration pods behind the gateway (to exercise multi-pod drain)
- POS agent app installed on a physical Android device (airplane-mode capable)

## Matrix

| # | Scenario | Steps | Expected |
|---|----------|-------|----------|
| F1 | Airplane-mode exactly-once | Enable airplane mode → make cash-in sale → confirm `queued_offline` (202) → disable airplane mode | Queue drains within ~30s; exactly ONE transaction in `pos_transactions`; customer not double-charged |
| F2 | App kill with queued item | Airplane mode → queue a sale → force-kill app → restart → go online | Queued item survives (AsyncStorage) and syncs once |
| F3 | Duplicate retry / double-tap | Online → fire same payment twice rapidly (double-tap Pay) | Second request replays the first response or gets 409; ONE transaction row |
| F4 | Token expiry during sync | Queue sale offline → let auth token expire → go online | Replay refreshes Bearer token from AsyncStorage; sync succeeds after re-login; no silent loss |
| F5 | Processor down, internet up | Block Stripe/Square/Adyen egress (staging firewall) → make card payment | Circuit breaker opens after 3 failures; breaker state visible in Redis (`cb:*`) and shared across pods; queued/clear error, no crash |
| F6 | Multi-pod drain | Queue 100 payments → restore connectivity with 2 pods running | Exactly 100 transactions, no duplicates (SKIP LOCKED) |
| F7 | Pod kill mid-sync | Start drain of 100 queued items → `kubectl delete pod` mid-batch | Orphaned `processing` rows requeued within 5 min (`requeue_stale`); all 100 eventually sync once |
| F8 | Server restart with claim held | Kill pos-integration between idempotency claim and completion → client retries | Stale claim renewed after 2 min OR failed-claim retry succeeds; no stuck 409 loop |
| F9 | Duplicate offline enqueue | Offline → submit same sale twice (retry button) | `duplicate: true` from `/queue-offline-payment`; one queue row; syncs once |
| F10 | Redis unavailable | Stop Redis → make payments + queue sync | Service stays up; idempotency falls back to DB claim table; breakers degrade to process-local; loops keep running |

## Pass criteria
- All F1–F10 pass with zero duplicate financial transactions in
  `pos_transactions` / `offline_queued_payments` / `idempotency_records`.
- Only then is 10/10 claimable.

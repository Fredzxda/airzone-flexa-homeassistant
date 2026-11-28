# Native Flexa integration — design draft

Target: legacy FLEXA 1.x, initially validated on 1.1 via EW41B Modbus TCP. No cloud dependency.

## Existing configuration baseline
Unit ID 1, TCP port 502, timeout 3 s, inter-message gap 200 ms, single-register requests. Zone base = zone number * 256. Offsets: state 0, min 1, max 2, target 3, master 4, measured temperature 10. Temperatures signed int16 / 10. System registers 0–24; presence bitmap at 9. Existing polls: climate/state 30 s, presence 60 s, diagnostics 60–3600 s. Verify bitfield semantics against existing templates before implementing writes.

## Manager contract
One async transport owner; all polling and commands use it. Concurrent callers, serialized wire transactions. Bounded queue (initial 32), monotonic absolute deadline (initial 120 s), retry delay 5 s outside wire lock. Failed zone does not block healthy zones during retry delay. Read-modify-write and readback serialized with respect to other HA writes; external Tacto changes remain possible. Confirm from fresh register reads, never optimistic entity state. Validate values and masks. Readback mismatch retries only while command remains current. Explicit success/failure/expired/superseded results. Do not retry non-idempotent operations blindly. No stale writes after reset; invalidate queued work using generation counter. Polling must retain fair access. Global loss circuit breaker after 120 s confirmed continuous loss, not a single failed poll; retain low-rate health probes. All values configurable where appropriate.

## Migration
Preserve climate entity IDs and consumers; inventory Template Climate actions, scripts, automations, sensors, Google Assistant and NSPanel first. Never run two active clients against production bridge during migration. Keep existing configuration and rollback plan. No production deployment until simulation and user-approved cutover.

## Acceptance tests
- Concurrent calls never overlap transport operations.
- Lost write response followed by matching readback succeeds without redundant write.
- Temporary unavailable zone recovers without blocking other zones.
- Persistent loss expires requests; no late writes.
- Masked updates preserve unrelated bits.
- Latest ordinary command wins; maintenance sequences preserve ordered steps.
- Reset invalidates stale commands; restore snapshots only after zones return.
- Simulate 2026-11-28 zone 2 state read failure during restoration from 30 to 22 C.
- Polls are fair and do not fabricate values when reads fail.
- Diagnostics distinguish read failure, write failure, verification mismatch, timeout and supersession.

Draft only; not deployed. HACS packaging and RTU transport are later milestones.

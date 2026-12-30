# Communication experiments

Development candidate only; do not install on a live controller until CI and the operator approve.

Options expose TCP (MBAP) and RTU over TCP, grouped or unit reads, opt-in raw
packet debug logging, mobile notification service and automatic recovery.
Existing entries default to TCP and burst. IDs and journal scope remain
unchanged. Unit polling covers the same register set as burst polling,
but produces more traffic. No automatic fallback or change to cache
invalidation, timeout, spacing or command retry semantics.

Protocol changes are deliberately two-step: submit options to suspend
admission, drain and close the old client; change only the gateway's
protocol (EW41B Modbus for TCP or None for transparent RTU); confirm to
reload. Never change the gateway before the first step. Abandoning the
second form leaves polling paused; restore the original gateway protocol
before reloading the entry. No second client is opened for validation.
Automatic electrical recovery is disabled when changing transport.
Do not start a protocol experiment with unresolved recovery obligations.
If ordinary commands are in progress the form refuses the change; retry.

Raw frames are logged only with detailed diagnostics and debug logging
enabled. Downloadable diagnostics include categorized session counters,
not raw frames or endpoint details. Counters do not prove that a timeout
originated on RS485: a passive serial observation would still be needed.
Physical RTU-over-TCP acceptance remains pending.

## Qualification of 0.1.1 candidate

The owner confirmed green CI at 6841c44. The next candidate adds a real
loopback TCP lifecycle test with independent RTU CRC16 encoding, fragmented
responses, verified FC06, two-step transport handoff in both directions,
unchanged registry IDs, and no simulated electrical operation. CI must pass
before deployment. The loopback server does not model EW41B serial timing.

For the physical experiment, keep automatic recovery off, capture EW41B
counters and use passive tcpdump on port 502. Begin with TCP/burst under
unchanged EW41B settings; then select RTU over TCP in options, wait for the
confirmation page, change the gateway to None (reboot gateway only if needed),
and confirm. Inspect received RTU CRC, lengths and responses; compare equal
register coverage and time windows. If the flow is abandoned or HA restarts
mid-handoff, restore the gateway to the protocol saved in the entry before
reloading. Do not cut Flexa power or start an additional Modbus client.

## Configurable inter-operation delay (0.1.3 candidate)

The options form exposes a minimum pause of 200–1000 ms after completion
of each Modbus exchange (including failure); default remains 200 ms.
Both TCP and RTU over TCP use the same transport pacing, for reads,
writes and readbacks. The 3 s I/O timeout and recovery procedures remain
unchanged. Ordinary polling command budgets add only the extra spacing
above 200 ms so the new delay does not consume the previous I/O budget.
Health interval, polling cadence, cache freshness and write/recovery
deadlines are unchanged. Long gaps may slow unit polling and delay
commands. No automatic adjustment, electrical action or protocol
fallback. Options changes use the existing guarded reload; diagnostics
expose the effective value. Existing configuration and journal identity
are preserved.

After the four transport/read-mode comparisons, use RTU over TCP/burst,
keep the gateway serial gap at 10 ms and compare 200, 500 and 1000 ms
inter-operation delay, independently from changes to the gateway gap.
Physical acceptance remains pending.

## Configuration retry usability (0.1.4 candidate)

The options guard waits for the current ordinary poll to finish, with a
bounded lock acquisition. The startup and polling locks prevent a new
scheduler read racing the final admission check. Durable obligations,
active commands and maintenance still block a change; no pending
operation is canceled to make a configuration change succeed.
Rejected options retain submitted values using HA suggested values.
The two-step physical protocol confirmation is unchanged.

## Display continuity and bounded polling retries (0.1.5 candidate)

The last confirmed values are held in a separate volatile display cache.
Climate, global mode and register displays can survive a transient read
failure, bounded by the existing freshness limits (30 s for presence,
60 s for normal registers, 1800 s for slow system registers). A failed
read never refreshes a confirmed timestamp. Real absence clears the
affected zone immediately. Maintenance, health suspension and diagnostic
mode transitions invalidate display evidence. Strict samples, Tacto
presence entities, zone flags, electrical qualification, command
admission, temperature limits and recovery use the original strict
observations, not the display cache. Displayed climate states expose
data_stale and control_ready; register and mode displays expose data_stale.
Commands can still be refused while the UI shows last confirmed values.

Ordinary failed polls receive at most one expedited retry (2 s target
delay, subject to the serialized scheduler) before normal scheduling
resumes. A failed presence probe also receives one expedited retry while
not suspended; real absence does not accelerate the health cadence.
Invalidated system registers are due again immediately after contact
returns. No PyModbus autonomous retries or concurrent clients.
Wire-operation statistics count every physical attempt, including retry
failures. Diagnostic zone display availability measures time-weighted
session availability independently from strict control readiness.


## FC04 read-only experiment (0.2.0-dev.6)

The opt-in `read_only_fc04` option defaults to false. Only ordinary
individual reads of register 9 and the documented zone master (offset 4)
and measured temperature (offset 10) are eligible. Unknown system words
(including the provisional register 20 interpretation), all mixed blocks,
diagnostic/recovery reads, snapshots and write verification stay FC03.
Burst mode therefore changes only its existing register-9 probe.
No extra requests, fallback, polling cadence change or new connection.
Both backends support the same restricted API. Changing the option uses
the existing guarded reload and disables automatic power recovery until
explicitly re-enabled. Downloadable diagnostics report logical operations
by function code in the current session independently of historical totals.
Hardware comparison on 2026-12-30: 89/100 FC03 and 92/100 FC04 successes
across two small mixed experiments; no differences in successful paired
reads. These observations establish feasibility, not a statistically
significant improvement. Compare register-9 errors in production, holding
the backend, transport, pacing and polling strategy fixed.

Ordinary startup journal checks no longer imply a restoration notification.
Actual recovery execution and failed startup routing retain alerts.

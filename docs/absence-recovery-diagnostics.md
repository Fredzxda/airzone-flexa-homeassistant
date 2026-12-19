# Automatic recovery: intermittent presence probe failures

Incident reproduced on 19 December 2026: all configured zones returned a valid
zero presence word after an isolated failed probe, followed by another failed
probe and valid zeros. The automatic recovery option was disabled on the real
installation, so this is not evidence that an enabled recovery failed.

The policy now tolerates one consecutive missing probe, bounded by the
existing maximum observation gap (30 seconds between observations, at most
60 seconds between valid observations with one miss). Unknown is never a
positive absence observation. A candidate begins only at the first valid
zero following live full presence and a complete fresh settings snapshot.
The 120-second threshold remains; two consecutive valid zero reads after a
miss are required. Two consecutive failures, a long gap, partial return
after candidacy, or a maintenance epoch change invalidate the candidate.
One attempt per episode; a new full presence observation is required to rearm.

No changes to the durable recovery engine, electrical qualification, live
mode verification, final pre-cut presence check, journal protection, settings
restoration or ordinary command suspension. An incomplete or stale snapshot
still blocks recovery. Damper position diagnostics remain separate work.

Downloadable diagnostics now include runtime.automatic_absence_recovery:
enabled, last_admission_result, evidence_state, armed, candidate_present,
attempt_consumed, consecutive_missed_probes and consecutive_zero_reads.
These fields are read-only and do not contain the saved settings or journals.
The admission result reflects the last scheduler evaluation, not a promise
that the durable pre-cut checks will succeed.

## Explicit maintenance button during a confirmed all-zone loss

The existing maintenance button can be available during a health-only
suspension, independent of automatic opt-in or automatic candidacy.
It requires a configured and qualified power switch, recent valid zero
presence, two consecutive zero reads, a complete validated confirmed
settings snapshot no older than 15 minutes, and no competing recovery or
durable obligation. The ordinary and automatic 60-second snapshot
requirements are unchanged. The existing durable coordinator still
rechecks live mode and all-zone absence before OFF and restores settings
after the Tactos return. Loss of Modbus communication alone, an expired
snapshot or an unqualified switch does not authorize the button.
The 15-minute window is a conservative explicit-recovery limit, not a
manufacturer specification. Longer outages require a separate guided
recovery procedure rather than silently using stale settings.

Diagnostics include manual_maintenance_available and
manual_absence_recovery_available; they are read-only eligibility views.

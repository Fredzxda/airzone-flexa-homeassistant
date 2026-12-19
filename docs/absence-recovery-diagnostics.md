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
still blocks recovery. Manual recovery when all zones are absent and damper
position diagnostics are separate work, not implemented by this change.

Downloadable diagnostics now include runtime.automatic_absence_recovery:
enabled, last_admission_result, evidence_state, armed, candidate_present,
attempt_consumed, consecutive_missed_probes and consecutive_zero_reads.
These fields are read-only and do not contain the saved settings or journals.
The admission result reflects the last scheduler evaluation, not a promise
that the durable pre-cut checks will succeed.

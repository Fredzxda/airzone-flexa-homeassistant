# Recovery preflight robustness (0.2.0-dev.1)

Incident 2026-12-21: confirmed all-zone absence, automatic recovery admitted,
then the single owned read of register 0 expired before OFF. A prepared
checkpoint remained and startup/maintenance blocked normal probes.

The fresh pre-cut mode and presence checks now accept up to three attempts
within ten seconds each. Existing transport pacing and retry delay apply;
the original electrical reservation still expires at 30 seconds. A valid
contradictory mode or any returned configured zone cancels immediately.
If either read remains unconfirmed, classify it as a pre-dispatch
cancellation. Existing compare-and-save cancellation guards remove only
the checkpoint known to have been created by this invocation, with no
pending electrical or legacy obligation. Storage failures remain blocked.
Health suspension remains active; ordinary presence probes can resume,
but ordinary writes cannot. No retry of OFF, no weakening of restart,
post-cut or startup repair checks.

An already persisted prepared checkpoint from an older interrupted
invocation still requires explicit repair. Do not infer no electrical
dispatch from a checkpoint loaded after a restart. No storage migration.

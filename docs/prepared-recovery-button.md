# Explicit recovery of an interrupted preparation (0.2.0-dev.2)

A restart does not discard an existing prepared recovery checkpoint.
If it is the only intact obligation, has the same controller, switch and
zones, has no pending/incoherent power marker or other incident, and the
current mode matches the saved mode with all configured zones confirmed
absent, the integration may qualify the configured switch using exclusive
read-only probes. The regular maintenance button becomes available after
the normal switch qualification delay and repeated confirmed probes.
Ordinary commands remain suspended. No cut is triggered by these probes.

An explicit button press revalidates the checkpoint, switch, mode and
absence and obtains a new electrical reservation. The durable engine
advances the same checkpoint to power_started before sending OFF, uses the
existing supervised OFF/ON sequence and restores the original settings.
It does not delete or replace a loaded checkpoint on the assumption that
no OFF was sent. Any checkpoint already at power_started or later retains
the existing startup continuation rules (no second OFF). Returned zones,
a changed mode, unavailable switch, missing/corrupt journal, another
incident or uncertain communication prevent admission. Failed recovery
retains durable evidence and startup protection.

This change covers the prior 2026-12-21 incident still present after the
0.2.0-dev.1 update. It does not repair other journal states or automatically
publish/install a release.
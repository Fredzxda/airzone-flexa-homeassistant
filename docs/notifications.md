# Incident notifications

Approved design; runtime implementation pending.

- Optional mobile recipients (multiple), persistent Home Assistant notifications, and native incident events.
- Configurable critical, prolonged outage and recovery notifications.
- No notification for isolated Modbus errors or successfully retried commands.
- Notify prolonged zone loss or communication loss (120 seconds by default), automatic restart initiation, failed power restoration, incomplete settings restoration and failed reinitialization.
- Deduplicate by integration entry and incident identifier; update existing notifications when severity or details change.
- Persist active incidents across reloads and restarts. Send recovery only for previously reported incidents.
- Notification delivery failures must never interrupt power restoration or register recovery.
- Include affected zone, expected and observed values when available. Do not claim physical damper confirmation from register readback.
- Mobile actions are optional. Require authenticated, current incident-specific authorization; reject stale, duplicate or concurrent requests. If secure authorization cannot be verified, link to the authenticated HA interface instead of executing a command directly.
- A retry of settings restoration must not implicitly trigger another power cycle.
- Implement alongside restoration and automatic recovery; test delivery failure, deduplication, persistence, stale actions and recovery.
- No production configuration changes until approved migration.

## Full reinitialization outcome

Report success only after confirmed power restoration, all configured zones present, completion of the reinitialization sequence, verified original targets, enabled states and night bits, and resolved maintenance. Register readback is not physical damper confirmation. Report incomplete or failed recovery separately, with affected zones and expected/observed values where known. Return of the presence bitmap alone is not success. Notification failure must not block recovery. Individual Tacto loss never triggers automatic power cycling; only prolonged confirmed absence of all configured zones may qualify, subject to safety checks.

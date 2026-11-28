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

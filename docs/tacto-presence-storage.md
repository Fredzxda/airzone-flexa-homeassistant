# Persistent Tacto history

Versioned snapshots preserve last confirmed state/time, loss count, latest loss/return/duration, open loss and maintenance marker. Restore sets current state unknown until a fresh probe. Invalid payload or changed zone configuration is rejected atomically; runtime must expose a diagnostic and must not silently overwrite it. Storage writes are serialized and identical snapshots are skipped.

Runtime wiring is pending: load before polling; flush immediately on loss/return and maintenance transitions, periodically (five minutes) for ordinary confirmation timestamps, and on unload/stop. The adapter does not schedule these operations itself. Explicit maintenance lifecycle still pending. A loss spanning downtime has an observed interval including the unobserved gap, not proven continuous absence. No complete event log yet, only counters and latest event details. Storage tests use a fake adapter, not HA filesystem. Tests not executed locally.

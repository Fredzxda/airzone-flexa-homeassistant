# User-approved intervention design

Use Home Assistant Repairs as the authenticated resolution UI, with persistent notification and optional mobile notification. Expose normal, degraded, maintenance, intervention_required and critical states and explicit reason. Repairs must be tied to the entry and incident revision; stale actions must not operate hardware.

Switch mismatch: show saved and configured switch identities. Allow explicitly confirmed replacement, manually restored power (verify switch/Modbus), or reconfiguration. Never automatically energize a replacement. Preserve power obligation until verified; then resolve settings obligation separately.

Invalid settings: show per-zone validation errors, allow retry, correction with current zone limits and configured zone set, or explicit abandonment accepting verified live settings. Warn that temporary minimum/maximum targets and enabled states may remain. Archive original evidence before modifying journals; never require editing .storage or reinstalling. Archive must remain accessible through diagnostics and must not expose secrets.

Read-only diagnostics should remain available in intervention state when power and transport conditions permit; never during active power cut or exclusive maintenance. Ordinary writes and automatic restart remain blocked until resolution. A failed verification retains the obligation. No automatic new power cycle from a repair.

This commit adds a pure resolution contract and state classification only. Concrete backend, authenticated Repairs flows, translations, incident persistence, read-only polling policy and lifecycle wiring remain to be implemented. The backend must enforce authorization, validate live settings and identity, archive durable evidence, and clear obligations only after verification. Do not expose this contract as a callable service until those requirements are implemented.

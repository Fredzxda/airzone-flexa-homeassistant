# Changelog

## 0.1.6

- Expose pending commands and their requested register values on climate entities.
- Report last command status, duration and attempts, and uncertain physical state after unconfirmed commands.
- Preserve confirmed state without optimistic writes; prioritize readback after failure.
- Track entity command latency and strict control readiness in diagnostics.
- Add regression tests for expiry, confirmation, superseded requests and statistics persistence.
- Retain the existing verified command retry policy (120-second command deadline).

Dashboard customization is optional: consumers can use `command_pending` and `command_uncertain` to display feedback without changing the climate state.

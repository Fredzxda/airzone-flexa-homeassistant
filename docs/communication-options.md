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

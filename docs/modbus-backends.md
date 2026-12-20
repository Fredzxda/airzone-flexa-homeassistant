# Experimental Modbus backends — 0.2.0-dev

Base: the qualified 0.1.7 production commit. PyModbus remains the default
and its original request implementation is retained unchanged. TModbus
is available as an explicit alternative via modbus-connection 4.12.8.
The versions match Home Assistant 2026.12.3: pymodbus 3.13.1,
tmodbus 1.1.0. CI pins these exact reference versions, while the integration
manifest declares minimum versions to comply with Hassfest and HA's own
package constraints. This development candidate targets that HA release.

## Scope and invariants

- One runtime, one transport, one command manager and no competing sockets.
- Same FC03/FC06, addresses, read block sizes, verification, request budget
  (3 seconds), and configurable post-exchange gap (default 200 ms).
- No automatic fallback or internal response retries. Close a failed link
  before the next request, including after cancellation; async teardown
  must drain on unload or backend change.
- RTU over TCP uses a socket-carried serial connection with the backend's
  standard framing; it does not change the gateway's physical serial settings.
- Changing backend requires the existing serialized options reload and
  disables automatic electrical recovery. No gateway change is needed when
  the protocol is unchanged. Entity IDs and persisted recovery journals stay.
- No changes to the health, presence, durable recovery, power, restoration
  or command-manager algorithms.
- Detailed PyModbus diagnostics retain raw-frame tracing. TModbus diagnostics
  report operations/results and typed failures, not raw frames.

## Qualification plan

1. Run transport contract and independent loopback TCP/RTU tests, including
   malformed replies, exceptions, lost links, cancellation and reconnection.
2. Run native HA configuration/reload, system and durable recovery tests.
3. Validate physical operation on the reference backend before switching.
4. Compare both engines on the same gateway, firmware, protocol, register
   schedule, spacing and time window. Record successful exchanges, failures
   by category, latency, reconnects, display availability and control readiness.
5. Roll back to PyModbus by changing the option if any regression is observed.
   Re-enable automatic recovery explicitly only after hardware qualification.
6. Study migration of the reference backend to modbus-connection and HA's
   shared connection API separately, as well as alternative reconnect policies.

No hardware result is implied by simulator tests. Do not deploy this
development version as a stable release.

# System tests — six-zone Flexa TCP simulator

Run with Python 3.14 and the same HA/pymodbus versions as the storage suite:

```sh
python -m pip install 'homeassistant==2026.11.0' 'pymodbus==3.13.1'
python -m unittest discover -s tests/system -v
```

The independent simulator binds only 127.0.0.1 on an ephemeral port. It models
FC03/FC06, six-zone registers, presence bitmap, connection interruption, Modbus
exceptions and acknowledged-but-ignored writes. Every request is recorded with
a monotonic timestamp. Production transport and 200 ms pacing are used, along
with native runtime, entities and actual HA storage; no physical controller or
real HA installation is contacted.

First acceptance batch: six-zone reads and commands, common mode, timing,
Tacto loss/return, no unit fallback after burst rejection, disconnect/reconnect,
readback mismatch and persisted statistics/startup hold after restart.
Tests force selected existing polling deadlines to avoid waiting full intervals;
they do not change production intervals or introduce new polling.

Electrical acceptance batch: real HA switch services drive the loopback power model.
Tests verify the durable checkpoint and pending marker at OFF dispatch, all six
zones restored after simulated reset, ON-only startup continuation, unconfirmed
ON with verified degraded control, and passive electrical requalification.
The 30-second switch gate and ordinary 15-second health polling remain real-time;
only the electrical tests shorten TCP pacing and maintenance settle sleeps.
The fresh recovery test now presses the native maintenance button and checks
duplicate admission refusal. Two additional tests cover no-switch preparation
and persistence across reload, and stale/stop-mode refusal. Loopback identity
is explicitly mocked only for these request tests. Remaining milestone-4
coverage: full HA platform/flow lifecycle and automatic absence policy. This model is not a thermal/physical Flexa
emulator and cannot establish actual damper movement or RF timing.

### Bounded electrical test execution

The production transport disables autonomous pymodbus reconnects: the next
paced request owns reconnect, just as the command manager owns retries.
An explicit TCP test verifies that a peer disconnect does not create an
unowned connection. Simulator teardown closes client sockets before waiting
for the listener, with a five-second cleanup deadline. Electrical tests keep
the actual 30-second qualification gate but bound simulated Tacto return to
ten seconds and fresh recovery to thirty seconds. Phase diagnostics distinguish
qualification, maintenance and post-maintenance polling. The suite-wide
240-second timeout is unchanged.

Automatic absence recovery is opt-in and requires a configured qualified switch.
The pure policy requires a full live observation in the current maintenance
epoch, a fresh snapshot at the first all-absent observation, and 120 seconds of
continuous confirmed absence. An unknown probe, gap or partial return breaks
that evidence; a new attempt after consumption requires a full return. The
owned coordinator rechecks presence before OFF. System tests shorten policy
and probe timing for the automatic-path tests only; production values remain
unchanged. No additional periodic Modbus requests.

### Native lifecycle suite

A separate lifecycle job initializes HA's real base functionality, loader,
config-entry manager, entity/device registries, platforms and service registry.
It enrolls the loopback simulator through the native configuration flow,
checks all platform types, calls climate/button services, reloads/unloads the
entry and verifies stable entity IDs, durable manual repair and no orphan
polling. The only installation predicate patched is loopback identity, which
production deliberately rejects. HA's browser frontend and real physical
controller remain release-stage checks. CI pins pymodbus to the HA 2026.11.0
Modbus dependency version, 3.13.1; the custom integration declares its own
requirement rather than loading the unrelated YAML Modbus integration.

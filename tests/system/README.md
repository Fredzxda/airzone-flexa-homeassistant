# System tests — six-zone Flexa TCP simulator

Run with Python 3.14 and the same HA/pymodbus versions as the storage suite:

```sh
python -m pip install 'homeassistant==2026.11.0' 'pymodbus==3.12.1'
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
The fresh recovery test currently invokes the durable coordinator directly.
Remaining fixed milestone-4 coverage: full HA platform/flow lifecycle and
fresh maintenance request wiring through the runtime/native interface. This model is not a thermal/physical Flexa
emulator and cannot establish actual damper movement or RF timing.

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

Remaining fixed milestone-4 coverage: full HA platform/flow lifecycle,
fresh maintenance request wiring and electrical simulator (including interrupted
recovery and requalification). This model is not a thermal/physical Flexa
emulator and cannot establish actual damper movement or RF timing.

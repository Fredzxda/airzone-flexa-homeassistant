# Field observation: delayed master Tacto resynchronization

Observed on 2026-12-08 on a legacy Flexa 1.x system with four configured
zones. All times are local (Europe/Paris). Source: Home Assistant recorder,
native integration cached register sensors and owner's physical observation.
This is a single incident, not a validated detection rule.

## Timeline

- 17:26:35: communication lost during a reported mains outage.
- 17:31:04: power switch reported ON.
- 17:31:19: first confirmed register 9 value after the outage: 15 (0x000F).
- 17:31:27: global mode read as 0 (previously 4, heating).
- Owner reported three Tactos reconnected, but master still displayed
  something resembling `nrEd` (no network). Exact display not photographed.
- HA data gaps and intermittent Modbus failures occurred during the incident.
- 17:41:40: system registers 18 and 19 still both 225.
- 17:43:26–27: global mode returned to 4, register 18 to 300 and 19 to 180.
  Owner reported spontaneous master resynchronization.
- 17:44:29: successful zone 1 read confirmed original target and enabled bit,
  and changed measured temperature.

## Observations

| Address | Before outage | Master unsynchronized | After resynchronization |
|---|---:|---:|---:|
| 0 (global mode) | 4 | 0 | 4 |
| 9 (presence bitmap) | 15 | 15 | 15 |
| 18 (meaning unverified) | 300 | 225 | 300 |
| 19 (meaning unverified) | 180 | 225 | 180 |
| 256 (zone 1 state) | 0 | 4 | 0 |
| 259 (zone 1 target, tenths C) | 220 | 225 | 220 |
| 260 (zone 1 master flag) | 1 | 1 | 1 |
| 266 (zone 1 temperature, tenths C) | 226 | 226 | 221 |

Zone 2–4 targets stayed at 210, 215 and 230 respectively. Their measured
temperatures varied, unlike the master during its reported disconnection.
System register 4 (clock) reset after the outage. Other available system
register values were unchanged. Registers 21–24 were unavailable during
part of the interval; their last successful values were zero.
No manual Modbus write, power operation or integration modification was
performed by the assistant to induce or resolve this observation.

## Interpretation and limitations

Register 9 and the zone master flag did not distinguish physical master
network loss from normal operation in this case. Register 9 may reflect
a retained/configured presence state during some startup conditions; do
not redefine its semantics on the basis of this single observation.
The equality of 18 and 19 at 225 and their subsequent restoration suggest
possible global temperature bounds or a fallback value tied to master
synchronization. Neither the register meaning nor a universal signature
is established. A flat temperature alone is not evidence of disconnection.
The approximate display text is consistent with network loss, not an
independent measurement of radio traffic.

## Follow-up

On naturally occurring recurrence, capture the display, timestamps, mode,
presence, 18/19, and master zone values before, during and after recovery.
Check whether the same pattern holds with different target temperatures,
normal stop mode and stable communications. Distinguish stale samples
and failed reads from confirmed register values. No deliberate electrical
cut is required for this investigation.

No detection logic, cache behavior, automatic recovery authorization or
restoration procedure is changed. Do not trigger an electrical cut or
restore settings solely from 18/19 or an unchanged temperature.

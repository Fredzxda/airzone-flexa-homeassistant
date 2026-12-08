# Legacy migration recipes (preflight only)

These are generic, non-installing examples for an owner-reviewed migration.
They do not change a running Home Assistant installation, allocate entity IDs,
or authorize an electrical operation. Substitute the verified local mapping
before using them. Never use these examples while the legacy Modbus hub is active.

## Identity and compatibility

Match by native unique ID suffix (not the generated entity ID or translated
name). Save old entity ID, name override, area, aliases, icon, exposure,
consumer list and rollback action locally. The native integration has a
single controller device; explicitly restore each climate's area and exposure
if necessary. Native unique IDs must not be changed to imitate legacy IDs.

| Native suffix | Legacy contract |
| --- | --- |
| zone_N | climate: auto/off, sleep/none, temperature, limits, 0.5 °C step |
| presence_bitmap | numeric bitmap; unknown/unavailable is not zero |
| zone_enabled_N / zone_night_N / zone_schedules_disabled_N | binary states; unknown/unavailable is not off |
| zone_state_word_N / zone_master_word_N | raw register words; verify signedness |
| zone_minimum_N / zone_maximum_N / zone_target_N / zone_current_N | °C (signed tenths decoded) |
| system_register_A (except 9) | unsigned raw word, address A |
| system_mode | select: off/cool/fan/heat; raw read alias 2 maps to heat |

Use direct native registry mapping only for equivalent contracts. Some YAML
Modbus entities have no registry entry: unloading their producer frees the ID,
rather than allowing a registry rename. For registered legacy entities, reserve
a reversible retirement name; disabling alone does not necessarily free the
ID. Disable consumers before renaming: HA may rewrite some references. Audit
actual references after each transfer, restoring the original intended public
ID in the consumer if necessary. Preserve original names/areas/aliases and
voice exposure separately. Keep the four local climate IDs and verify
Google Assistant YAML exposure, NSPanel calibration and dashboard behavior.
No direct .storage edit. Do not retain both active producers.

For legacy signed int16 diagnostic sensors, a direct rename to an unsigned
native word can change the state (e.g. 43520 versus -22016). If preserving
the numeric historical contract is required, use a local read-only template
sensor with the old ID and a distinct native source ID. Availability:
`{{ is_number(states('sensor.flexa_native_raw_word')) }}`.
State:
`{% set v = states('sensor.flexa_native_raw_word') | int %} {{ v - 65536 if v >= 32768 else v }}`.
Do not evaluate an unavailable value as zero. Keep the native raw register
unsigned. Audit legacy signed/unsigned declarations individually.

Experimental comma-separated burst sensors and offsets beyond the supported
11-word blocks are not required native interfaces. Replace their consumers
with decoded native entities where available; retire test-only sensors after
checking references and retaining history/rollback as appropriate. Do not
expand polling solely to reproduce old experiments.

## Command wrappers

Retain existing script IDs, fields and queuing policy where they are used.
The example placeholders below are generic; configure the explicit local
zone map first. Keep inputs strict: missing/invalid inputs stop rather than
becoming an OFF command. Native service calls enforce availability and perform
verified masked commands through the shared manager. Do not add a direct
Modbus write, a forced update, a cached read-modify-write or a fixed sleep.

### Zone activation (zone, marche)

Example script sequence (generic four-zone mapping):

```yaml
mode: queued
max: 4
fields:
  zone:
    description: Configured zone number
  marche:
    description: Boolean enabled state
sequence:
  - variables:
      zone_map:
        "1": climate.flexa_room_1
        "2": climate.flexa_room_2
        "3": climate.flexa_room_3
        "4": climate.flexa_room_4
      room: "{{ zone_map.get(zone | default('') | string) }}"
      requested: "{{ marche | default(none) | bool(none) }}"
  - if:
      - condition: template
        value_template: "{{ room is none or requested is none }}"
    then:
      - stop: Invalid zone or enabled state
        error: true
  - action: climate.set_hvac_mode
    data:
      entity_id: "{{ room }}"
      hvac_mode: "{{ 'auto' if requested else 'off' }}"
```

### Night mode (zone, actif)

Same explicit zone map and validation; replace the requested variable with
`{{ actif | default(none) | bool(none) }}` and the final action with
`climate.set_preset_mode`, passing `preset_mode: "{{ 'sleep' if requested else 'none' }}"`.
Do not turn the zone on merely to change its preset.

### Global mode (mode)

Example wrapper for callers using numeric modes 0, 1, 3 and 4:

```yaml
mode: queued
max: 2
fields:
  mode:
    description: "0 off, 1 cool, 3 fan, 4 heat"
sequence:
  - variables:
      options:
        "0": "off"
        "1": cool
        "3": fan
        "4": heat
      requested: "{{ options.get(mode | default('') | string) }}"
  - if:
      - condition: template
        value_template: "{{ requested is none }}"
    then:
      - stop: Unsupported system mode
        error: true
  - action: select.select_option
    target:
      entity_id: select.flexa_native_mode
    data:
      option: "{{ requested }}"
```

The native select's state, not the signed raw register or translated display
label, is authoritative. A local French template select can retain its
existing entity ID, expose Arrêt/Froid/Ventilation/Chauffage and map its state
from off/cool/fan/heat; its action can call the updated numeric-mode wrapper.
Availability must require a valid native state. A legacy French mode sensor
can use the same mapping. Keep the native select under a distinct entity ID.
An existing toggle script can keep the rule Froid -> Chauffage, otherwise
Froid for the other three valid modes; invalid/unavailable must stop.

## Recovery and cutover order

A legacy loss-alert notification may carry an action button to the old reset
script. Disable the old alert automation and retire outstanding action
callbacks before cutover. Do not translate a stale notification tap, legacy
retry, scheduled event or absence trigger into an explicit native maintenance
request. The existing reset script may command a physical switch directly:
remove that path, not just its Modbus calls. Keep manual maintenance accessible
through the native button only after separate authorization. Initially leave
automatic absence recovery disabled, optional switch unbound and notifications
optional. Do not install an automatic replacement for the reset script.
Confirm no script or recovery remains in flight before moving any IDs.
The absence of a Repairs issue or an idle script state does not establish
that physical restoration has finished.

1. Complete local inventory and obtain owner approval, restorable backup,
   verified switch/power and settings baseline, and a maintenance window.
2. Disable legacy automations and writers, including clock and old
   notification callback. Stop scripts safely only if no obligation is pending.
   Remove only the legacy Airzone YAML hub from active configuration; validate
   configuration and unload/restart HA as appropriate. Confirm zero legacy
   traffic at the gateway before starting the native integration.
3. Enroll the exact reviewed candidate without switch, notifications or
   automatic recovery initially; do passive observations outside the native
   clock correction window unless clock writing is explicitly inhibited.
4. Verify read-only values and wire blocks, then transfer IDs, reconfigure
   local wrappers and recheck consumers. Keep retired definitions for rollback.
   Ensure no legacy raw writer or forced polling remains active.
5. Separately authorize native command tests, then restore personal departure
   policy and voice/dashboard access. Verify Google Assistant sync and NSPanel
   actions. Qualify the switch and deliberate maintenance later, as specified
   in the hardware acceptance protocol.
6. Roll back only after resolving any native obligation; unload native and
   verify traffic stopped before restoring legacy producers.

All example scripts require local configuration validation and real service
acceptance after the authorized cutover. The examples have not been executed
against a production instance. Do not publish local IP addresses, entity
registries, assistant credentials or raw configuration in this repository.

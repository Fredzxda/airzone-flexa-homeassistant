# Migration and physical acceptance — owner approval required

## Baseline and boundary

Component, TCP simulator and native Home Assistant lifecycle validation are
complete at cd35cff (545 tests, owner confirmation). This is not hardware
qualification. Target: Flexa 1.x over a single TCP-to-RS485 gateway; initial
installation has four active zones, with a six-zone address map. No RTU
transport is implemented in this candidate. Do not start a second active
client while the existing hub is running.

## A. Read-only preflight (no production changes)

- Verify actual HA version, gateway endpoint/unit, configured zones, raw
  system mode, presence bitmap, and any optional switch identity using existing
  HA state/configuration only. Do not open a second connection to the gateway.
- Export a restorable HA backup including configuration, registries, automations,
  scripts, dashboards and integration storage. Check backup access and rollback
  procedure. Record legacy state and a complete zone settings snapshot; do not
  proceed if a maintenance or restoration is outstanding.
- Refresh the inventory in current-installation-inventory.md. Identify every
  consumer of each legacy entity, script, service, sensor and automation,
  including Google Assistant, NSPanel, external clients, scenes and helpers.
  The existing inventory is dated 2026-11-28, not a current exhaustive audit.
- Agree the precise ID mapping and compatibility plan with the installation
  owner. No database or .storage edits. Never delete recovery journals.
- Verify that disabling the old hub removes all background reads and that no
  script, clock sync or other automation can still send raw Modbus writes.
  Document how to disable only the relevant Airzone hub if others are in use.

## B. Compatibility matrix before cutover

| Legacy function | Native replacement or required action |
| --- | --- |
| Four Template Climate zones | Native climate entities; preserve legacy entity IDs by controlled registry rename, one zone at a time; verify zone association. |
| Zone activation/night/target scripts | Native climate turn_on/turn_off/set_hvac_mode/set_preset_mode/set_temperature; retain wrapper scripts where called externally. |
| Global mode selector | Native shared select; explicitly map legacy option strings to off/cool/fan/heat, including consumers comparing state text. |
| Presence bitmap | Native diagnostic presence_bitmap; check numeric type, unavailable/unknown behavior, and consumers. |
| Tacto presence | Native per-zone connectivity binary sensors; unknown is not absent. |
| Zone state/enable/night and raw mode sensors | Not all legacy raw/derived entities are exposed. Use native climate attributes or confirmed cached samples via compatibility entities. Audit each consumer; do not add independent polling. |
| Other raw system and diagnostic registers | Inventory actual users first; not all registers are exposed by the candidate. Keep needed functionality through the single manager, or defer cutover. |
| Daily clock correction (register 4) | Not implemented in the candidate. Preserve the existing daily 04:15 correction through a single-manager operation before retiring the legacy writer; preserve high bits, validate weekday/hour/minute and handle minute rollover. Do not run legacy writer in parallel. |
| Legacy recovery scripts/automations | Disable only after outstanding work is resolved, verify new maintenance and repair pathway. Never translate a legacy retry into a fresh cut. |
| Presence automations, NSPanel, Google Assistant, dashboards | Preserve personal policy outside integration. Verify IDs and expected modes/presets/attributes and refresh bindings only where needed. |

No automatic migration of legacy in-flight restoration data is implemented.
A live unresolved restoration is a stop condition, not permission to initialize
an empty native inventory. Native new-installation confirmation is only for
new native journals after the old obligations have been resolved.

## C. Owner-authorized cutover (initially no electrical control)

1. Select a maintenance window when interruption is acceptable; establish
   physical access and a working local controller/thermostat.
2. Disable relevant legacy automations and scripts, unload the old Airzone
   hub, and verify no remaining TCP requests from the legacy client.
3. Install the exact reviewed candidate, not an arbitrary moving branch.
   Use native config flow with agreed zones and identity. Initially omit
   the optional electrical switch and leave automatic absence recovery off.
   Do not press the maintenance button at this stage.
4. Verify read-only setup, fresh presence, mode, state, limits, target and
   measured temperatures against independent local Tacto readings. Monitor
   errors, latency and availability; inspect actual request timestamps.
5. Apply the agreed entity registry mapping. Keep legacy definitions and
   rollback backup; avoid overwriting existing entity IDs or creating
   duplicate producers. Check consumer states and startup/reload behavior.

Stop on unexpected write, inconsistent register, missing expected zone,
unresolved obligation, new systematic errors or incorrect mapping.

## D. Controlled tests, separately authorized

| Test | Acceptance evidence |
| --- | --- |
| Passive operation | Existing 200 ms minimum inter-request pacing; ordinary presence/system reads and 11-register zone bursts, no fallback. Compare representative traffic and error/latency statistics with legacy baseline. |
| One zone target | User-approved small in-range change; confirmed readback plus local Tacto observation; restore original value and verify. |
| Activation and night preset | One approved zone, preserve unrelated bits; verify final original state. |
| Shared mode | Only if owner authorizes a suitable operating mode; never change solely to satisfy a test. Confirm read alias 2 and preserved upper bits. |
| HA reload and restart | Same entity IDs, no duplicate clients/tasks, persistent statistics and confirmed settings. No new cut. |
| Clock synchronization and compatibility | Verify required clock operation and all active legacy consumers before permanent cutover. |
| Optional switch | Bind and qualify only in a dedicated, reviewed configuration/migration procedure. No switch binding change while recovery evidence is pending. |
| Manual maintenance | Owner-authorized, supervised, complete snapshot, verified journal before OFF, one cycle only, restore all configured zones. Confirm physical behavior separately from register readback. |
| Recovery after fault | Prefer simulator evidence; do not deliberately corrupt live journals or induce uncontrolled power loss. If a real incident occurs, preserve evidence and observe safe continuation. |
| Automatic absence recovery | Keep disabled until previous gates pass and owner explicitly enables it. Do not intentionally force RF outages just for a production test. |

The initial no-switch configuration cannot currently be reconfigured to add a
switch through a native reconfigure flow. Before the electrical phase, agree
and implement a safe binding migration or perform an approved new enrollment
only when the original native obligations are demonstrably resolved. Never
change switch identity by directly editing storage.

## E. Rollback and release

- With no outstanding recovery: unload native integration first, verify its
  connection and polling stop, undo entity ID remapping using the agreed
  mapping, restore legacy configuration/automations, restart the old hub and
  verify original values. Do not run both clients at once.
- With a pending ON, checkpoint, restoration or intervention: do not simply
  uninstall, clear storage or re-enable competing automation. Preserve all
  evidence, establish safe physical power and resolve the obligation through
  the reviewed recovery procedure first. Escalate if confirmation is impossible.
- Record every test's actual result (pass/fail/not run), candidate SHA, date,
  before/after state and sanitized evidence. Register verification is not
  evidence of actual damper movement.
- Before Marketplace: update user documentation, verify actual supported HA
  and library versions, optional notification configuration and supported
  behavior, license/branding and current publication requirements. No claims
  of RTU support or six-zone hardware testing without evidence. Review original
  requirements against implementation, including notification delivery and
  diagnostics, and disclose any limitations.
- Release, tag, main merge and catalog submission each require owner approval.
  Keep all private installation details and raw journals out of public docs.

## Sign-off

Preflight: not run. Compatibility audit: pending. Hardware writes: not
authorized. Electrical tests: not authorized. Production cutover and
publication: not authorized. No live changes were made to create this plan.

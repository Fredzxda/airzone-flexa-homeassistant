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

### Read-only inventory refresh (2026-12-06)

A partial live inventory was obtained from existing Home Assistant state and
configuration APIs, without opening a new Modbus connection or modifying HA.
Core 2026.12.0 reported no Repairs issues; that does not prove that legacy
restoration obligations are clear. Four zones were present (bitmap 15), and
the legacy mode was heating (raw word 4). Existing diagnostic burst entities
returned 11 words from two zones; this is preliminary legacy evidence only,
not qualification of the native scheduler or of system-wide blocks.

Confirmed consumers: four climate entity IDs, four NSPanel configuration
automations (including shared climate/calibration references), a departure
automation using per-zone enabled flags and the legacy activation script,
a loss-alert automation calling the legacy reset script, the daily raw Modbus
clock writer, and Mushroom dashboard cards using the presence bitmap and
the legacy global mode selector. The dashboard compares the **French state
strings** (Arrêt/Froid/Ventilation/Chauffage), not display labels. Native
select options are off/cool/fan/heat; renaming alone cannot preserve those
comparisons. Explicitly map template conditions and service option arguments
or preserve the legacy selector as a compatibility wrapper without raw
Modbus writes. Preserve the climate entity IDs, auto/off and sleep/none
semantics, and numeric bitmap. Preserve enabled flags and script contracts
until all callers are migrated. Zone state, master word, min/max/target/current temperatures and enabled,
night and schedule-disabled flags now have native read-only entities backed
by the existing 11-word burst (CI validated at b30a39c, owner confirmation). No independent polls or fallback.
Experimental offsets 11–13 remain outside the burst; audit actual consumers
before considering further reads. A subsequent read-only audit confirmed the
legacy YAML TCP hub, current switch used by the legacy reset script, four
Google Assistant YAML exposures and script contracts. No live changes.
External consumers, restorable backup, precise owner-approved ID mapping and
legacy restoration state still require confirmation. Keep the exact private mapping in the
owner's local inventory, not in public documentation.

Native scheduled system traffic consists of FC03 blocks 0–8 (9 words),
10–20 (11 words), 21–24 (4 words), plus the existing independent presence
probe at 9. Normal configured-zone reads are 11-word bursts. Initial passive
hardware acceptance must compare actual requests and results on the gateway,
with the legacy client completely stopped first. Schedule the passive-only
window outside the 04:15–04:25 local clock correction window (or explicitly
inhibit the native clock writer before an extended read-only trial); a clock
write is still a write and requires owner approval.

## B. Compatibility matrix before cutover

| Legacy function | Native replacement or required action |
| --- | --- |
| Four Template Climate zones | Native climate entities; preserve legacy entity IDs by controlled registry rename, one zone at a time; verify zone association. |
| Zone activation/night/target scripts | Native climate turn_on/turn_off/set_hvac_mode/set_preset_mode/set_temperature; retain wrapper scripts where called externally. |
| Global mode selector | Native shared select; explicitly map legacy option strings to off/cool/fan/heat, including consumers comparing state text. |
| Presence bitmap | Native diagnostic presence_bitmap; check numeric type, unavailable/unknown behavior, and consumers. |
| Tacto presence | Native per-zone connectivity binary sensors; unknown is not absent. |
| Zone state/enable/night and raw mode sensors | Native read-only zone state/master/temperature sensors and enabled/night/schedule-disabled flags use confirmed cached samples. Map their IDs or preserve local wrappers; unknown/unavailable is never off. No independent polling. |
| Other raw system and diagnostic registers | All 25 system words are now exposed by scheduled bursts and the independent presence probe, CI validated at b30a39c, owner confirmation. Other zone offsets must still be audited. |
| Daily clock correction (register 4) | Implemented as a bounded daily 04:15–04:25 check through the single manager (CI validated at b30a39c, owner confirmation); preserves high bits and tolerates two minutes including rollover. Retire the legacy writer. Do not run legacy writer in parallel. |
| Legacy recovery scripts/automations | Disable only after outstanding work is resolved, verify new maintenance and repair pathway. Never translate a legacy retry into a fresh cut. |
| Presence automations, NSPanel, Google Assistant, dashboards | Preserve personal policy outside integration. Verify IDs and expected modes/presets/attributes and refresh bindings only where needed. |

No automatic migration of legacy in-flight restoration data is implemented.
A live unresolved restoration is a stop condition, not permission to initialize
an empty native inventory. Native new-installation confirmation is only for
new native journals after the old obligations have been resolved.

### Compatibility implementation and migration rules

Native unique ID suffixes per configured zone are `zone_state_word_N`,
`zone_master_word_N`, `zone_minimum_N`, `zone_maximum_N`, `zone_target_N`,
`zone_current_N`, `zone_enabled_N`, `zone_night_N` and
`zone_schedules_disabled_N`. These read confirmed cached values only.
Temperatures are decoded as signed tenths of a degree; the master register
remains an unsigned raw word. The schedule-disabled bit is read-only.
Missing zones, failed bursts and suspended control do not expose false/off
or stale readings. Use registry mapping for existing callers; keep the
unrelated local presence policy outside the integration.

Keep the native global mode options language-neutral (off/cool/fan/heat).
The local legacy French selector may remain as a template wrapper reading the
native select and translating options back through select.select_option.
It must not call any legacy Modbus writer. Alternatively, update all consumers
and use the native select directly. Do not have two command implementations.
Retain existing script IDs where needed; delegate zone activation and night
mode to native climate turn_on/turn_off and set_preset_mode, global changes
to the native select, and explicit maintenance to the native button after
the required authorization. Do not redirect automatic legacy loss alerts to
the maintenance button: notifications and optional native absence recovery
are separate from a deliberate maintenance request. Check actual parameter
contracts and current mode handling before writing local wrappers.

See [legacy migration recipes](legacy-migration-recipes.md) for the concrete
wrapper patterns, signed-word compatibility and collision-safe registry
handoff. Local Google Assistant YAML exposure depends on the exact climate
entity IDs; cloud assistant settings are not evidence of local YAML exposure.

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

Native reconfigure now supports adding, replacing or removing the switch when
all existing obligations are clear (CI validated at b30a39c, owner confirmation). The untouched old marker
requires explicit Repairs identity confirmation after reload. When no other
obligations remain, this yields switch_repaired; confirm the separate startup
retry in Repairs to resume ordinary polling in degraded mode. Electrical
requalification is passive and automatic cuts remain disabled until explicitly
enabled. Endpoint and zones remain immutable.
Never change switch identity by directly editing storage.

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

Preflight: partial read-only inventory refreshed; backup and remaining consumer/obligation checks pending. Compatibility audit: in progress. Hardware writes: not
authorized. Electrical tests: not authorized. Production cutover and
publication: not authorized. No live changes were made to create this plan.

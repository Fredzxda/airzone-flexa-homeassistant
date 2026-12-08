# Native integration roadmap — fixed delivery milestones

Updated 2026-12-08. Latest owner-confirmed green CI: `b30a39c` on
`dev/native-integration` (all seven jobs). Historical milestone 4 baseline:
`cd35cff` (545 tests, owner confirmation). Native hardware qualification remains open.

## Fixed scope and delivery rule

The five milestones below are fixed. New exceptional combinations of failures
are backlog items, not new release gates, unless they demonstrate an actual
safety violation or prevent the intended end-to-end workflow. Component tests
are not proof of runtime or hardware behavior. Do not mark a milestone complete
until its stated acceptance criteria pass.

| Milestone | Status | Acceptance |
| --- | --- | --- |
| 1. Recovery engine | Complete within component scope | Existing recovery, approvals, combined damage, durable evidence, fail-closed behavior; CI at `38b6d60`. |
| 2. Final recovery release | Complete within component scope (CI at `b45eb8a`) | Verify resolved obligations and live approved settings, preserve complete archive, restore ready inventory, remove active hold last, resume ordinary startup normal/degraded, resume interrupted release. |
| 3. Native Home Assistant integration | Complete within component scope (CI at `08173c6`) | Wire config-entry runtime, strict inventory lifecycle, controller identity, HA switch adapter, Repairs workflows, diagnostics, optional notifications and persisted statistics; exercise issue lifecycle and restart/unload. |
| 4. Complete system validation | Complete (CI at `cd35cff`, owner confirmation) | Six-zone Modbus TCP simulator, end-to-end HA lifecycle and fault tests, ordinary burst traffic and timings, safe electrical requalification. |
| 5. Real hardware and release | In progress — compatibility entities CI validated; local migration preparation; hardware trials not authorized | Explicit user authorization for hardware trials, migration, documentation, release review and separate approval before main. |

## Completed milestone 3 delivery

The config-entry runtime now owns the strict journals, paced transport, command
manager, durable startup, bounded retry, burst polling, confirmed settings,
presence/statistics persistence and optional switch supervision. Existing entries
are never provisioned on startup. Native configuration now binds an explicitly confirmed fixed IP/port/device
identity, validates zones and mode read-only, and consumes durable new-installation
authority before provisioning. No verified physical serial is available; a
changed physical endpoint requires manual identity verification. Native global Repairs now routes the durable recovery phases and offers explicit
advanced actions for evidence/settings revisions and peer repair. Diagnostic sensors and redacted downloads now expose existing counters,
health, Tacto history, and electrical qualification without additional reads.
Optional mobile notification delivery uses a bounded independent worker.
Persisted manual recovery confirmation/cancellation, legacy-only restoration
and interrupted preparation now have native Repairs paths. Notification messages
follow HA French or English language. Component CI is the milestone 3 gate;
full HA frontend, fresh maintenance request and hardware behavior are exercised
in the fixed system validation/release milestones. Native climate entities now use
confirmed burst samples and verified commands: zone AUTO/OFF, target and
night preset, plus one common system mode selector. They do not poll separately.
Entity ID migration and frontend/hardware validation remain in the later milestones.

## Completed milestone 4 delivery

An independent six-zone FC03/FC06 loopback TCP simulator and a separate CI
system-test job exercise the production transport, native runtime and real HA
storage. First batch covers addresses, burst-only polling, 200 ms pacing,
concurrent commands, Tacto loss/return, transport failure, refused bursts,
readback mismatch and restart. Electrical system tests now exercise actual HA
switch services, six-zone restoration after fresh cut, ON-only interrupted
startup, degraded control and passive real-time requalification. Native maintenance requests now use the same durable coordinator through
an explicit HA button, with complete fresh snapshot, mode and electrical gate,
serialized admission and no-switch manual preparation. Failed requests can
only resume existing durable obligations. The final system acceptance batch adds native loader/config-flow, platform,
service, registry, reload/unload and manual repair lifecycle tests. The automatic absence policy is now opt-in:
120 seconds of continuous confirmed absence, fresh complete pre-loss snapshot,
qualified switch, no outstanding obligation, and a final owned presence check.
Unknown communication never authorizes OFF. The final lifecycle CI batch
aligns pymodbus to HA 2026.11.0 (3.13.1), declares the direct requirement,
and registers pre-stop runtime drain with no new cut during close. See
tests/system/README.md. Real browser frontend and hardware remain milestone 5.

## Current milestone 5 delivery

See [migration and hardware acceptance](migration-and-hardware-acceptance.md).
Begin with a read-only inventory of current consumers and unresolved recovery
obligations. No parallel active Modbus client. Preserve entity IDs or explicitly
map callers, including raw sensors and daily clock correction. System raw registers 0–24, daily clock correction, controlled switch
reconfiguration and cached zone compatibility entities are implemented and
CI validated at `b30a39c` (owner confirmation). Read-only audit confirms
legacy scripts, YAML Modbus and local Google Assistant exposure. See
[legacy migration recipes](legacy-migration-recipes.md) for registry mapping,
signed-word compatibility, script contracts and cutover checks. Final owner
mapping, backup, obligation review and physical acceptance remain open. Automatic recovery remains disabled during
initial hardware trials. User approval is required before any live cutover,
write or electrical recovery test. Publication/main approval is separate.

## Development rules

Finish each milestone before moving to the next. Group work by usable
functionality. Do not expand the release scope for hypothetical recursive failure
combinations. Unexpected data must fail closed with a human-readable diagnosis
and a safe next action (restore access/storage, verify physical state, or
restore known valid backup evidence); do not suggest deleting journals or
reinstalling. The supported runtime path must be usable without manual file edits.

## Deferred improvement backlog (not additional milestones)

- Arbitrary conflicting readable incident/approval histories and post-reconstruction
  divergent payloads.
- Late switch/zone identity changes during global repair.
- Recovery of a lost/corrupt independent global record and oversized archival
  evidence; retain the manifest hold and request a known valid backup or support
  rather than silently reset obligations.
- Additional recursive storage fault combinations and optimized archive storage.
- Unexpected new evidence during the final release remains blocked; verify and
  restore the already approved physical settings or known valid journal backups
  before retry. Do not bypass the hold.

## Existing component design and history

See [previous roadmap](roadmap-recovery-history.md) for the full recovery design,
validated increments, original acceptance matrix and safety requirements.
See [incident storage](incident-storage.md) and [integration tests](integration-tests.md)
for implemented behavior.

## Non-negotiable safeguards / release gate

- Switch and notifications remain optional.
- No new periodic Modbus polling for recovery supervision. Reuse normal
  observations and bounded recovery operations. Ordinary reads stay burst-only,
  without automatic fallback to individual reads.
- No new OFF during interrupted recovery or repair. A matching known pending ON
  may be restored with the existing guards; a replacement requires explicit
  identity/action approval. Requalification requires stable ON for 30 seconds
  and two fresh successful presence reads, plus clear obligations.
- Separate functional recovery from electrical qualification. When safely
  verified, degraded normal control is preferable to a permanent lockout.
- Every blocked state needs a documented safe next action, even if it is waiting
  for physical repair, identity verification or writable storage. No promise of
  normal control if safety cannot be established; no bypass of safeguards.
- Preserve original settings/approvals and evidence, serialize operations,
  reject stale approvals, and verify persisted state and relevant registers
  before clearing obligations.
- Unit, integration, real-storage, simulator/system tests, HACS and hassfest
  must pass within their respective scopes before release. Component CI is
  not a substitute for full runtime, frontend or hardware validation.
- Work on dev/native-integration only; no main changes or live HA installation
  changes without separate explicit approval.

# Recovery integration tests

test_integration_startup combines real DurableStartup, DurableRecovery, PowerController, CommandManager, MaintenanceExecutor, CheckpointExecutor and SwitchHealth. Only physical switch, register bus, journal/checkpoint storage, incident lookup and settle delays are simulated. Tests verify confirmed and unconfirmed ON restoration, failed live mode validation and retry, register-only continuation and interrupted preparation. Each recovery is bounded by a two-second test timeout; no physical equipment is contacted. Real Home Assistant Store adapters, runtime lifecycle and notification integration remain separate future tests.
## Next integration layer

The startup fixture now also exercises real SwitchReconciliation, feeding confirmed register 9 reads from CommandManager into SwitchHealth. Four scenarios cover successful release, remaining settings, renewed startup evidence and storage failure. No extra physical commands are expected. Probe scheduling itself is still simulated.

## Validation roadmap

1. Retain unit tests and expand real-component integration tests, including interruptions at durable stage boundaries.
2. Exercise actual storage adapters with Home Assistant test fixtures and recreated instances.
3. Build a Flexa V1.1 simulator using a local PyModbus TCP server in GitHub Actions, with up to six zones, burst reads and controlled faults.
4. Exercise Home Assistant lifecycle, entities, services and notifications using a compatible pytest-homeassistant-custom-component environment.
5. Combine Home Assistant and the TCP simulator in system tests; add coverage reporting and selected real timing tests.
6. Validate against physical Flexa hardware before release, with explicit user approval for electrical operations.

Keep fast simulated timing for routine CI. The simulator is not proof of hardware equivalence. HACS/hassfest validation remains separate from functional validation.

## Suite layout

Integration tests live in `tests/integration/`, unit tests in `tests/unit/`, shared recovery fixtures in `tests/fixtures/`. Separate GitHub workflows run each suite. System tests are reserved for later.

## Stage boundary interruption

Two integration tests cover twelve cancellation scenarios before and after saving each register-stage checkpoint (enable, minimum, maximum, restore_target, restore_state, verify). Recreate coordinators and storage adapters with the retained checkpoint and register state, then verify two zones with different limits, targets and states, preservation of unrelated state bits and no electrical commands. This simulates cooperative cancellation, not abrupt process death or actual disk persistence. Partial writes within a stage remain a separate test target.

## Partial register writes

Two further integration tests exercise ten scenarios: interruption between the two zone writes, and interruption after the first zone write takes effect but before its read-back, for each of the five write stages. Fault injection is at the simulated bus boundary, not inside CommandManager or CheckpointExecutor. Assert that only the first zone has reached the interrupted stage, protection remains active, and no outstanding command or lock survives cancellation. Rebuild the runtime from the real checkpoint export/restore format through a JSON round trip and the retained register/journal contents. Verify the first already-applied write is not retransmitted on resumption, the second is dispatched, the applicable stage settling delay is requested again, both zones' original settings and unrelated state bits are preserved, and no electrical command occurs. These tests cover cooperative cancellation, not transport timeout/retry or real HA disk persistence.

## Live communication faults

Six integration tests cover a lost write response after application, a failed read-back, transient Tacto absence, three exhausted write attempts, persistent Tacto absence during the three attempts, and a failed final verification read. The real manager and checkpoint executor process simulated TransportError and presence-register changes; no process restart is performed. Transient errors resolve within the three-round batch, with a five-second retry delay requested. Persistent failures retain the original checkpoint identity and settings, block ordinary writes and new power operations, and resume through explicit DurableStartup.retry after communication returns. A failed final verification read is retried without register writes. The final verification mismatch (actual wrong value) and automatic runtime scheduling of retries remain separate concerns. All timings and physical transport are still simulated.

## Confirmed final discrepancies

Final verification distinguishes unavailable readings from confirmed mismatches. If any final read is unavailable, no corrective writes are dispatched in that pass. If every final read succeeds and differences remain, validate power obligations, presence, mode and limits before correcting only the mismatched targets, then mismatched state bits, using existing bounded batch retries. Revalidate and read all final values again. At most one corrective pass per invocation; the checkpoint stays at verify until all checks succeed. Four integration tests exercise selective correction, persistent drift and explicit retry, mixed unreadable and mismatched registers, and a mode change blocking correction. One unit test checks failure classification. These tests do not guarantee simultaneous register consistency or validate the future automatic retry scheduler.

## Real Home Assistant storage integration

A separate storage-tests job in the Integration tests workflow installs Home Assistant Core 2026.11.0 (the declared minimum supported release) on Python 3.14 (HA requires >=3.14.2). It runs five tests in tests/integration/storage with real HomeAssistant objects and actual Store adapters, without monkeypatching Store or using the HA test plugin's storage mocks. Each case uses a disposable config directory, checks actual .storage JSON and recreates the HA instance/adapter; one runs real durable startup and register recovery from the saved checkpoint. No full HA bootstrap, process restart, hardware or actual settle waits yet. The fast suite remains on Python 3.13 and deliberately does not discover the storage subdirectory (no __init__.py).

### Blocking durability findings before runtime activation

Inspection of HA Core 2026.11.0 homeassistant/helpers/storage.py shows that Store defaults to atomic_writes=False, logs WriteError/SerializationError without rethrowing in _async_handle_write_data, and may defer async_save while CoreState.stopping. JSON corruption can be moved aside and returned as missing data. Therefore awaiting async_save alone is NOT sufficient proof of durability for electrical and restoration journals. Before enabling runtime, require atomic writes, fail-closed handling and independent persisted-data verification, including shutdown, I/O errors, corrupt JSON and archived evidence. Verify that pending power obligations are not silently lost. This commit covers normal disk round trips, identity checks and recovery, not those failure scenarios. Cross-store transactions and actual abrupt process termination remain untested. Source: https://github.com/home-assistant/core/blob/2026.11.0/homeassistant/helpers/storage.py

## Critical storage hardening — first pass

Checkpoint, power, legacy restoration and incident factory now use VerifiedStore:
atomic HA Store writes, strict independent reads of the existing standard HA
storage envelope (no HA cache or corruption-to-None behavior), exact JSON
read-back after writes, refusal of shutdown-state writes, and shielding an
in-flight commit until completion on cooperative cancellation. Invalid JSON,
duplicate keys, invalid envelopes and I/O read failures block replay and leave
original evidence untouched. Missing files still mean no previous journal;
external deletion and loss of all storage cannot yet be distinguished from
first startup. A matching prior payload after a failed idempotent write is
sufficient evidence of persisted contents, not proof of a new write. This
does not establish hardware power-loss durability, cross-store atomicity, or
serialization across multiple live adapters. Runtime must prevent new power
cycles once shutdown begins and drain active recovery before unload. Emergency
ON restoration must remain independent of successful journal clearing.

Six additional real-storage TI cover corruption preservation, HA swallowing
an injected WriteError (including old marker retention), shutdown refusal,
a real filesystem path error, prevention of any electrical command when
the pending marker cannot be saved, and malformed envelopes/duplicate keys.
Write failures are injected at the HA file writer, while actual normal writes
and all reads use disk. Subsequent work: cancellation during disk commits,
shutdown racing with power dispatch, clear failure after ON, multi-journal
recovery and real process termination.

## Shutdown and electrical journal clearing

The real PowerStore now exposes a synchronous lifecycle gate checked by
PowerController at authorization and immediately before OFF dispatch, after
the last awaited switch-state check. It refuses stopping/final_write/stopped.
Emergency ON never calls that gate. If shutdown or a failed disk write prevents
clearing the pending marker, keep commands suspended and retain the marker
when the old disk contents survive. Startup can reconcile by sending ON only,
then verify persistence of the cleared marker. Four real-storage TI cover
shutdown before preparation, shutdown after the pending save, shutdown while
OFF, and an injected atomic-write failure after confirmed ON followed by
startup reconciliation. The switch is simulated; the actual HA service adapter
must also check shutdown immediately before OFF service dispatch, and runtime
must drain active recovery on shutdown. No guarantee of service availability
during HA shutdown or abrupt process/power loss. The present gate is optional
for standalone journals and mandatory on the real PowerStore path.

## Cancellation during real disk commits

Four real-storage integration tests hold the actual HA atomic file writer in
its executor thread, before or after replacing the file, using bounded thread
events. Cooperative cancellation (including repeated cancellation) must
not release either journal lock early, allow a queued read or write to
overtake the in-flight commit, or turn cancellation into apparent success.
The tests also inject WriteError, verify that a queued reader sees the prior
persisted marker on failure, and verify that cancellation of the pending
power save cannot dispatch OFF even if the save ultimately completes. A
subsequent successful write demonstrates lock release. Test timing is
event-driven; the file writer and disk reads are real except for the injected
failure. This does not simulate kill -9, OS crash, power loss, cancellation of
the internal shielded commit task itself, or concurrent independent adapters.
Runtime must own one adapter per key and drain outstanding commits before
event-loop shutdown. A writer that never returns will keep the lock held;
runtime shutdown escalation remains a separate design concern.

## Cross-journal startup matrix

The three matrix tests use real HA storage, with 48 independent combinations:
electrical marker clear/pending/incoherent, checkpoint absent/prepared/
power_started/minimum, legacy obligation absent/present, incident absent/present.
A matching pending obligation gets ON reconciliation before reading settings,
even if an incident or conflict will block further recovery. Once power is
confirmed and the cleared marker independently re-read, incident takes
priority over conflicting/legacy settings, then interrupted preparation,
then register continuation. Incoherence is retained and inhibits a new cut.
No automatic OFF occurs in any matrix case. Blocked cases preserve checkpoint,
legacy and incident contents and reject ordinary commands. Three additional
disk TI cover changed switch identity, corrupt checkpoint after ON recovery,
and unconfirmed ON with conflicting journals. Three TU cover routing of
mismatched pending identity, a successful ON without durable clear, and direct
power inhibition during startup/intervention even without a switch guard.
This is a representative matrix, not every possible storage state: manual
power workflow, corrupted electrical journals, storage disappearance and
concurrent cross-store mutations remain separate targets. Unconfirmed ON
with a settings conflict reports the conflict while keeping the electrical
obligation pending; the future repair UI must display both. Recovery does
not infer that a saved power_started stage proves a physical power cycle.

## Explicit journal inventory and disappearance detection

JournalInventory provisions the four critical journals with explicit empty
payloads, writing an initializing inventory first and a ready inventory only
after successful verified writes. Only trusted new-entry configuration may
call provision_new with explicit confirmation; any existing or partial
evidence refuses provisioning. The strict open_journals factory requires
every journal file to exist and never creates missing files on load/save.
DurableStartup accepts this inventory and checks it after attempting any
known, matching pending ON obligation. If the power journal itself is missing,
no electrical command is inferred. PowerStore checks the inventory before
saving a new pending marker, but not when clearing a known obligation after ON.
Seven disk TI cover first setup, each of five missing files, pending ON before
four types of missing non-power evidence, missing pending power, incomplete
provisioning, pre-existing uninventoried data, and deletion after startup
blocking a new cut. Existing low-level adapters keep optional lazy behavior
for isolated tests and legacy development data; the future real runtime MUST
use the strict factory and pass its inventory to DurableStartup. No automatic
migration, adoption, or repair UI is implemented. Total deletion cannot be
distinguished from a new entry by files alone; trusted config entry lifecycle
must prevent re-provisioning an existing entry. Inventory verifies existence
and envelopes, not atomic consistency between journals or ongoing external
file changes after the last check. One owner per entry remains required.

## Missing settings journal repair (first explicit repair path)

MissingSettingsRepair uses the strict inventory, real IncidentStore, existing
SettingsRepair and DurableSettingsRepair. Preview requires an intact ready
manifest, readable matching non-pending electrical journal, independently
confirmed power/controller (runtime callback), no other active incident and
no surviving nonempty settings obligation. It creates a durable incident with
the missing file names and shows verified live values; no register writes.
Explicit approval saves all zone settings before any register writes. The
existing restricted repair restores targets then state bits, verifies live
values and recreates only absent checkpoint/restoration files with empty
payloads. Re-created files must not replace existing or corrupt evidence.
The archived incident retains the missing-file list and approved settings.
On failure the original approval is resumed without changes. On success
ordinary startup retry revalidates the inventory before lifting suspension.
Six real-storage TI cover correction, acceptance of unchanged live settings,
failed write/recreation and persisted approval, surviving obligation, stale
approval/evidence and unconfirmed power. Tests use a simulated switch and bus.
This first path is intentionally limited to missing settings files with no
surviving obligations; corrupt files, missing power/incident/inventory,
conflicting obligations, unsupported mode, partial repair UI and automatic
retry scheduling remain separate work. The runtime must supply actual
controller identity verification and serialize cross-journal operations.

## Malformed settings journal repair

Extend missing-settings repair to syntactically malformed JSON (including
invalid UTF-8, duplicate keys and empty files). Differentiate malformed bytes
from filesystem I/O failures and valid JSON with an unsupported or mismatched
envelope: the latter are not eligible for this replacement path. Preview
captures exact bytes in base64 in the persistent incident evidence (limit
1 MiB per malformed journal). Explicit approval archives that evidence before
Modbus writes. After verified settings repair, compare the current malformed
bytes with the archived bytes before atomic replacement. A changed file,
new damage or surviving nonempty obligation blocks this path. Resume an
interrupted approved repair with the same settings and evidence; already
repaired empty journals need not be replaced again. Six additional disk TI
cover exact binary archive, changed evidence, replacement failure and
recreation, combined missing/empty journal, unsupported envelope and
surviving obligation. No electrical commands are issued. External file
changes outside the owning runtime between final comparison and atomic
replacement are not serialized; runtime must own all mutations. Larger
malformed files, valid JSON with invalid payloads or envelopes, missing or
corrupt power/incident/inventory files and conflicting settings need separate
explicit repair paths. Archive copies live in the incidents journal, not an
independent backup. Native Repairs UI remains unimplemented.

## Conflicting settings repair

ConflictingSettingsRepair shares the existing exclusive startup repair
session with missing/malformed settings repair. It reads both durable
snapshots and confirmed live values for the configured zones, exposing
invalid snapshots as unavailable candidates while preserving their raw
payloads. Explicit approval may use a complete custom per-zone selection.
Mode and live limits must be validated; the original snapshots are archived
before register writes. The existing durable settings repair, legacy and
checkpoint retirement and incident closure verify live values and retire
only archived matching evidence. An interrupted retirement resumes the
persisted approval and displays the original archived sources even if one
journal is already empty. Ordinary startup retry releases the block only
after reconciliation. Six real-storage TI cover three-source comparison
and custom selection, accepting live values without register writes,
invalid legacy candidate, changed evidence, partial retirement with restart,
and a single invalid checkpoint payload. No power commands are issued.
This path requires intact storage envelopes and raw checkpoint/settings
fields, a readable incident journal and confirmed controller/power. Invalid
or missing wrapper fields, damage combined with a surviving nonempty
obligation, stale approvals after new evidence, unsupported live mode and
native repair UI remain separate work. Runtime must serialize all mutations.

## Lost electrical journal repair

PowerJournalRepair uses the exclusive startup repair session and a distinct
invalid_power incident. Missing or syntactically malformed electrical journals
are never treated as clear. Preview records the exact original bytes (or
absence) and configured switch identity. Explicit confirmation means the user
has restored power independently. No ON/OFF commands are issued by this path.
Require a configured switch to report ON (or manual confirmation without a
switch), trusted controller identity confirmation, all configured zone presence,
and a recognized live mode including stop. Archive evidence before replacing
the journal, verify it again and verify electrical state after reconstruction.
For configured switches reconstruct a durable incoherence marker, preventing
further cuts until normal switch reconciliation succeeds. Without a configured
switch reconstruct a clear marker only after manual verification. Return
power_repaired with startup suspension retained; the caller must explicitly
retry ordinary startup to route any surviving settings obligations. An already
rebuilt marker with a matching archived active incident is resumable after
interruption. Seven real-storage TI cover missing/corrupt, manual confirmation,
wrong switch, incomplete power evidence, stale bytes, interruption after
reconstruction, preservation of conflicting settings, another active incident,
and a no-switch installation. The existing active incident is never displaced;
combined incident/power loss, unsupported envelopes or semantically invalid
power payloads, and incomplete inventory require separate repair paths.
Runtime must implement the trusted identity callback and UI routing.

## Lost incident history

IncidentJournalRepair is a storage-only repair for absent or malformed incident
journals. An explicit approval token binds the damaged bytes, storage identity
and all surviving electrical/settings obligations. Reconstruction writes only
the incident journal, atomically including the exact malformed bytes (base64,
up to the existing 1 MiB limit), raw surviving obligations and a durable
history-loss review hold. The original lost history cannot be reconstructed
from the remaining files. No switch or Modbus command is issued.
Startup retains priority for matching pending ON obligations but refuses
automatic settings replay while the hold exists: a surviving old snapshot
might predate a lost approval. An explicit prepare_settings_review atomically
converts the hold into a new conflicting-settings incident, even if no saved
settings remain; the existing verified settings repair must collect fresh
approval and verify live values before retirement. Existing separate incidents
retain priority. Seven real-storage TI cover surviving snapshots, exact archive,
changed evidence, failed reconstruction, pending electrical obligation and
optional switch. No automatic reconstruction of unknown schema versions or
valid JSON with malformed incident payloads; simultaneous missing/unreadable
peer journals require separate handling. Review uses existing supported
settings modes and runtime verification callback. Runtime must serialize all
mutations and wire the native Repairs UI. No periodic reads added.

## Inventory reconstruction without journal initialization

InventoryRepair explicitly reconstructs a missing or syntactically malformed
manifest, or a recognized same-controller manifest in initializing phase or
with an inconsistent list of known journals. The approval token binds the
original damage and all four persisted peer payloads (including incidents,
archives and approved settings). The complete strict peer set must be
readable; incident identity must match, and a known foreign checkpoint is
refused. A readable invalid settings snapshot is not interpreted as a
command. The replacement ready manifest atomically includes repair_evidence:
missing status, exact malformed bytes (base64, existing 1 MiB limit), or
the original readable payload. Validation accepts the original ready format
or the ready format with validated repair evidence. No peer file is written;
no switch or Modbus command is issued, and the startup suspension remains.
Normal startup retry retains ON priority and all remaining incident/settings
obligations. Nine real-storage TI cover active approvals, exact bytes,
complete interrupted initialization and inconsistent known list, incomplete
initialization with a missing peer, changed evidence, foreign/ready manifest,
write failure, pending ON and optional switch with history review.
Incomplete initial provisioning with absent peer files is deliberately not
treated as a new installation: no safe inference about lost obligations
is possible. Simultaneous damage, unsupported formats, mismatched identities
and missing peer evidence require a separate explicit recovery path.
Runtime must serialize all mutations; external writers are not coordinated.
No native Repairs UI or automatic retry is added by this change.

## Bounded automatic recovery

AutomaticRecovery owns a single asyncio task for initial durable startup or
an existing failed recovery. It retries only explicitly typed transient
faults or unconfirmed electrical recovery / unavailable register verification
with the startup block still in place. Default delays: 30, 60, 120, 240,
300 seconds between attempts (six attempts including the initial one).
Mode/limit changes, confirmed mismatches, missing/corrupt journals, unknown
errors and explicit intervention states do not trigger automatic retry.
VerifiedStore classifies actual read I/O failure and a normal save leaving
the exact previous payload intact as temporary, not arbitrary conflicting
read-back. Each retry re-enters DurableStartup, never fresh recovery or OFF.
The existing recovery presence wait and register batches are reused; there
is no additional periodic probe or change to normal burst reads. Existing
startup/maintenance guards stay active. A user retry or maintenance epoch
change supersedes a waiting timer; close cancels the timer or drains an
active attempt. Nine TU and four real-storage TI cover transient recovery,
backoff/exhaustion, confirmation/mode/corruption stops, deduplication,
supersession, unload, register and storage failures. Tests inject delay
callbacks, not wall-clock waits. Retry budget is per task, not persisted;
after HA restart the durable obligations are re-read and a new bounded
budget may be started. The real runtime is still unimplemented and must
own the task, invoke it only on startup/existing failed recovery, serialize
explicit repairs and report status/error to native Repairs; do not rearm on
every ordinary observation. No new notification dependency.

## Native Repairs, first adapter

RepairsBridge publishes one current native HA issue per explicitly registered
runtime entry, with translated English/French titles and descriptions.
Supported fix flows retry existing recovery, rebuild inventory or incident
journal with explicit preview/confirmation, or initiate a fresh settings
review after lost history. Raw evidence is never placed in issue data or
form placeholders. Backend evidence tokens remain authoritative. The bridge
rotates issue IDs when the next action changes; a successful intermediate
repair publishes the next issue before the old flow returns CREATE_ENTRY,
which HA uses to delete the old issue. Failed/stale/unloaded flows abort
without removing the active issue. Automatic recovery running or maintenance
ownership blocks actions. The future runtime must serialize issue publication
with its automatic recovery lifecycle and call bridge.close on unload.
Five real HA storage/issue-registry TI exercise native flow methods,
confirmation, unchanged peer bytes, follow-up issues, stale evidence,
verified retry and unload. No full HA frontend or websocket bootstrap.
Remaining flows (settings selection, switch identity/manual power, damaged
power/settings journals, and manual checkpoint confirmation), automatic
classification/publication of damaged journal states and runtime assembly
are separate work. Other known blocked states are displayed as nonfixable
issues for now; HA issue dismissal never changes durable protections.

## Native settings selection

RepairsBridge optionally receives a trusted settings power/controller verifier;
without it settings alerts are nonfixable. The native SettingsRepairFlow
detects the current operating mode inside an exclusive repair session,
presents available snapshots per configured zone, excludes saved limits that
do not match current limits, and accepts custom target (tenths of a degree),
enabled and night state. No choice is applied before a complete final
confirmation. Both settings engines revalidate the displayed live values
and saved approval under exclusive ownership; unrelated state bits are
ignored in comparisons and preserved in writes. Interrupted approved repairs
resume their saved settings without permitting replacement selection.
Raw journals and tokens remain server-side. The bridge routes known settings
incidents after intermediate repairs when the trusted verifier is supplied.
Five additional real-storage TI cover custom selection, two-zone mixed
selection, stale live evidence, saved approval and missing trusted verifier.
Frontend display, full runtime and classification, other legacy/switch/manual
power flows remain separate. Existing ordinary burst reads are unchanged.

## Native electrical journal repair

RepairsBridge optionally receives a trusted controller-identity verifier
with the exclusive repair owner. Without it electrical journal alerts are
nonfixable. PowerRepairFlow obtains on-demand diagnostics inside the
existing repair session: switch identity/state, controller confirmation,
configured and present zones, operating mode, surviving settings obligations.
No probes when a configured switch reports OFF/unknown. An unavailable
setting journal is unknown, not empty; the native path requires readable
settings peers (combined damage remains separate work). An incomplete
diagnosis only offers a fresh read-only check, never a confirmation.
The final approval is bound to the displayed diagnostics, including a
digest of both settings snapshots, and revalidated under exclusive
ownership. Existing electrical reconstruction then performs its archival
and verification steps without switch commands or Modbus writes.
A configured switch stays incoherent until fresh supervision requalifies
it; the next startup/recovery issue is published separately. Without a
switch, explicit physical power confirmation is still required. Mode zero
is supported here without changing mode. Six real-storage TI cover
preservation, blocked diagnostics/refresh, stale evidence, missing peers,
no switch in stop mode and verifier gating/routing. Runtime and actual
frontend remain to be integrated; no changes to normal burst reads.

## Native switch identity repair

The native switch-change assistant binds the previous electrical marker,
configured replacement identity, current reported switch state and surviving
settings snapshots to a server-side preview. It offers manual restoration
(no electrical commands), or one explicit ON authorization only for a known
pending ON, a correctly bound adapter and an unretired marker. Incoherent
but nonpending evidence and removed switches only permit manual verification.
The shared SwitchRepair engine archives original evidence before ON; the
native wrapper verifies trusted controller identity, all configured zones
and a supported mode before retirement. The new marker is incoherent when
a switch is configured, so new cuts remain inhibited pending fresh
supervision. After a partial retirement, ON is not reauthorized. Surviving
settings snapshots are not modified; the switch incident is atomically
replaced by a fresh settings review or the preexisting history review is
retained. A prior-switch checkpoint is not automatically replayed or
silently rebound. Native startup checks the active incident before decoding
the checkpoint, preserving this hold across restart. Six real-storage TI
cover explicit ON, manual, incoherence, stale evidence, interrupted closure
and no switch. The preceding diagnostic fixture now exercises both unknown
and off explicitly. Corrupt peer journals, existing unrelated incidents,
old unsupported switch incident formats and the runtime/actual frontend
remain separate work. Normal burst reads are unchanged.

## Historical settings after switch change

HistoricalSettings extracts only immutable zone values, mode and original
switch identity from a validated checkpoint. It does not expose a recovery
stage or recovery ID; strict executable checkpoint restore remains unchanged.
The trusted controller identity and complete configured zones are mandatory.
The candidate must match current mode, and the per-zone selector excludes
incompatible limits. Final settings approval, fresh live verification,
archival of original evidence and restricted target/state restoration use
the existing settings repair engine. Prior switch snapshots are not rebound
or replayed automatically; current electrical identity must already be
verified. When the current marker matches but a historical snapshot remains
without an incident, strict startup routes to a fresh settings review.
Existing saved approvals are resumed unchanged. Three TU and six real-storage
TI cover every stage, foreign/invalid data, replacement and removal, restart
after failed restoration, incompatible mode/limits, stale values and routing.
A configured replacement retains the electrical requalification hold.
The broader no-pending clean electrical identity mismatch, simultaneous
incidents, damaged peers, stopped settings mode and runtime/frontend remain
separate work. No ordinary polling or automatic power cycle changes.

## Concurrent electrical and settings incidents — first increment

An explicit electrical repair may atomically defer a recognized conflicting
or missing-settings incident. The optional deferred list in the version-1
payload is absent in existing journals; old payloads load without a rewrite.
At most one recognized settings owner may be deferred by one electrical
owner. All evidence, incident IDs, archived originals and approvals remain
unchanged. Only the active owner can mutate or complete its incident.
Electrical completion promotes the existing settings owner in the same
verified save, rather than creating a second approval or clearing it.
A history-loss hold is preserved. Unknown incident formats and concurrent
electrical owners remain blocked; they need the subsequent broader
reconciliation work. Existing repairs still require verified current power,
mode, limits and complete settings before writing registers. Three TU
and three real-storage TI cover priority, stale owner, atomic write failure,
invalid deferred data, switch replacement, missing power journal, restart
and interrupted promotion. Native routing after electrical completion
returns the promoted incident; runtime classification still pending.
No additional electrical command or periodic read is introduced.

## Concurrent incidents — clean switch identity changes

A strict startup now routes any changed persisted electrical identity
(including clean markers and previously unconfigured switches) to the
manual identity confirmation flow before settings replay or normal control.
A clean marker cannot authorize ON. Strict marker writes cannot silently
replace a different identity. The same verified, archived retirement as
for pending/incoherent markers applies; a newly configured switch must be
requalified. The deferred settings approval and history-loss hold remain
unchanged. If a matching pending ON remains unconfirmed at strict startup
with an active incident, electrical recovery retains priority rather than
offering an unusable settings dialog. Two unit tests and four real-storage
integration tests cover identity structure, clean replacement with approval,
new switch, removal with history hold, and unconfirmed matching ON.
The first increment is CI validated at 63d4a8f. Combined damage and multiple
independent electrical owners still require broader recovery.

### Config-entry runtime lifecycle

The real-storage suite now constructs the production runtime with isolated HA storage and an injected physical transport. It covers normal startup, burst polling, blocked missing inventory without implicit provisioning, config-entry setup/unload, persistence and rejection of an unbound identity or unit polling. The configuration flow remains deliberately disabled; identity verification, native repair routing, entity platforms and notifications are not yet wired. No physical deployment is authorized.

### Native configuration

The configuration flow validates a fixed IP/port/device binding and configured zones using read-only Modbus reads. A confirmed optional switch must already be ON. One-use durable provisioning tickets bind the exact scope and claim the config entry before creating journals; interrupted initialization and later loss never recreate an existing installation. Tests cover ticket reuse, interrupted claim, read-only validation and the native form. The controller identity is operator-confirmed network binding, not a verified serial number; native repair engines still independently verify live mode/presence.

### Native climate and shared system mode

Each configured zone receives one non-polling climate entity (AUTO/OFF, 0.5 degree target, none/sleep preset), plus one controller-wide mode select. Fresh presence and register samples are required; commands use verified read-modify-write/readback and preserve unrelated bits. No claimed physical damper/HVAC action, separate per-zone system mode, or extra periodic Modbus traffic. The legacy read alias 2 maps to heat; heat writes 4. Component tests exercise burst-backed state, masked writes, missing/stale samples, blocked commands, and multi-zone platform construction. HA frontend registration and physical behavior still require system validation.

### Guided global Repairs

The native bridge recognizes the existing global hold or recoverable storage loss; phase-specific actions are selected explicitly. The seven-step normal path (archive, physical power, reconstruct, approve, restore, retire, release) uses the tested engines, with new issue IDs per completed step and explicit choice/confirmation for settings. Advanced revision and peer recovery actions use the same guarded adapter. Raw journal bytes are not displayed. Tests exercise the complete normal path, preserved compatible approval and stale issue refusal, pending ON priority and a missing global record with a held manifest. Other blocked states remain fail-closed and require known valid backup evidence or maintenance. Full frontend and all advanced action paths still require system validation.

### Native supervision and notifications

Diagnostic sensors and downloadable diagnostics reuse runtime samples and persistent statistics. Unknown Tacto presence is not reported as absence. Notifications are optional, configured through the native options flow, and sent only on transitions via a bounded independent worker; failures cannot block register control. Tests cover passive observations, redaction, notification deduplication/failure, disabled notifications, and cumulative statistics after restart. The mobile service is restricted to notify.mobile_app_* and the message text is currently English. Full frontend and notification service validation remain in system testing.

### Remaining native repair routes

Manual no-switch confirmation resumes the persisted coordinator under startup/maintenance ownership; cancellation verifies unchanged settings before clearing. Legacy-only and interrupted prepared checkpoints use explicit existing incident-based settings review (no new cut, archive before restoration). French HA language selects French notification messages. Real-storage tests exercise confirmation, cancellation refusal, both single-source reviews and French delivery. The component suite does not establish full frontend or physical behavior.

### System suite

The new system job runs Python 3.14, HA 2026.11 and pymodbus 3.12.1 with an independent loopback TCP server. It validates real protocol framing, six-zone runtime commands, 200 ms pacing, rejection without unit fallback, Tacto return, communication interruption and persistent restart behavior. This is separate from component storage tests. See tests/system/README.md for scope and remaining acceptance.

### Electrical system tests

The loopback simulator now models power OFF and reset-on-boot. The actual HA service registry and EntityPowerSwitch execute the simulated operations; the service callback inspects durable journal evidence at dispatch. Three system tests exercise fresh six-zone recovery, ON-only startup continuation and degraded-to-normal electrical requalification. Real qualification time (30 seconds) and ordinary probe interval (15 seconds) are retained; only recovery TCP pacing and settle delays are accelerated, with the requested delay durations asserted. Fresh maintenance currently invokes the durable coordinator directly; UI/runtime request wiring remains within milestone 4.

### Native maintenance request

A diagnostic/configuration button requests fresh reinitialization only after
verified recent settings, allowed mode, no open obligations and (if configured)
a qualified power switch. The request returns after admission, prevents duplicate
requests, and is drained at unload. Without a switch, it persists a manual
checkpoint and routes to explicit Repairs confirmation. Failed execution can
only continue an existing obligation through bounded startup recovery. The
system suite now presses the button for the six-zone fresh cut, checks manual
checkpoint reload and refuses stale settings or stop mode. Automatic new-cut
policy is not implemented by this change; no new cut on communication failure.

### Native lifecycle acceptance

The separate HA lifecycle job exercises the real config-entry flow manager,
loader, platforms, services and registries against the isolated TCP simulator.
It checks identity retention, unload/reload, no orphan polling and manual
maintenance repair after reload. Direct pymodbus requirement and all CI pins
are aligned to the HA 2026.11.0 Modbus pin (3.13.1), with the legacy modbus
integration no longer a dependency. A pre-stop HA shutdown job closes the
runtime; new OFF dispatch is inhibited when closing. Browser rendering and
physical validation are not established by these tests.

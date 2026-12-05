# Native integration roadmap

Updated 2026-12-05. Baseline: `1b8d7bc` on `dev/native-integration`.
CI baseline: 272 unit tests, 23 conventional integration tests, 196 real-storage
integration tests; HACS and hassfest passed. See [integration tests](integration-tests.md)
for implemented behavior and limitations.

## Recovery work

Checked means validated within the existing component/test scope, not deployed
or verified on physical hardware.

- [x] Missing settings journals.
- [x] Malformed settings journals.
- [x] Conflicting settings obligations.
- [x] Missing or malformed electrical journal.
- [x] Missing or malformed incident journal.
- [x] Missing or incomplete inventory (complete readable peer set).
- [x] Bounded automatic retry of transient failures.
- [x] Reuse settings from a checkpoint associated with a previous switch.
- [x] Persistent multiple-incident handling and priority coordination (component scope validated at `4082968`; one electrical owner and one deferred settings owner, plus independent history-loss hold; combined damage and repeated electrical identity changes remain Priority 3).
- [ ] Combined journal damage and global recovery (read-only five-journal diagnostic validated at `834a7ce`; independent archival record and startup hold validated at `2b5d623`; manual electrical confirmation validated at `f1b46bf`; guarded reconstruction validated at `29c3614`; global settings selection and durable approval validated at `1ae0445`; guarded register restoration validated at `f65f463`; obligation retirement validated at `0e60a9c`; explicit settings approval revision validated at `b45de1b`; pre-reconstruction evidence revision validated at `e3664c7`; compatible settings recheck after retirement begins validated at `a9e10b1`; incompatible late approval revision validated at `5bb2caa`; deterministic late peer repair validated at `fa86a2f`; explicit partial-retirement roll-forward validated at `e961d7a`; active roll-forward settings recheck/revision validated at `0c80976`; nested active safety-journal repair validated at `b72bba8`; additional active non-safety damage revision validated at `1fc7e5b`; repeated damage during pending safety repair validated at `1b8d7bc`; explicit pre-reconstruction readable conflict review implemented, pending CI).
- [ ] Complete native Home Assistant Repairs workflows and routing.

## Priority 1 — Reuse prior-switch settings

Treat historical settings as candidates, not as executable recovery checkpoints.
Verify controller identity, configured zones, operating mode, limits and settings
structure independently of the obsolete switch identity. Show source provenance
and require a fresh explicit approval. Preserve original evidence; never
rebind an old electrical authorization or replay its recovery stage automatically.
Reject foreign controllers, incomplete zones, incompatible modes or limits.
Preserve existing saved approvals where safe; never silently replace them.

Acceptance: real-storage and unit tests for replacement/removal of a switch,
valid and invalid candidates, stale evidence, restart during approval and
restoration, verified retirement and zero unintended electrical commands.
After verified settings recovery the new switch must still satisfy fresh
requalification before OFF is permitted.

## Priority 2 — Concurrent incidents and durable obligations

Replace the single-active-incident bottleneck with a durable representation of
independent unresolved incidents (or an equivalent durable queue with explicit
ownership and dependency tracking). Preserve incident identities, evidence,
archives, approvals and partial completion. Define migration of the existing
single-active format, without discarding existing records. Electrical obligations
take priority over register restoration, while resolving one incident must not
close unrelated incidents or grant new power-cut authorization.

Acceptance: a switch change or missing power journal while a settings incident
with a saved approval is active; an existing history-loss hold; multiple
simultaneous incidents; interruptions at each persisted transition; stale UI
approvals and concurrent requests; archive or storage failure. Known matching
pending ON remains first, never send ON to an unapproved entity. After the
electrical issue is resolved, resume compatible existing approvals or require a
fresh explicit review if their scope has changed. Retain all other obligations.

## Priority 3 — Global recovery from combined journal damage

First increment: independently inspect exact bytes of all five journals without
requiring a valid peer, classify envelope/payload/identity faults, retain known
matching ON evidence, and bind the diagnosis to entry/controller/switch/zones.
No repair or hardware action is authorized by the diagnostic alone. Oversized
or inaccessible evidence has no comparison token; a safe archival/access
strategy is still required. The independent record now captures all five exact byte observations with
explicit confirmation and verified read-back, and prevents ordinary startup or
narrow repairs from bypassing the archive. Known matching pending ON remains
first. A manual electrical confirmation now verifies the current bound switch (or
manual/no-switch path), controller identity, configured zone presence and mode,
and atomically advances to power_confirmed. Known matching pending ON must
first be fulfilled through startup. No original journal is changed, and the
next phase must reverify physical conditions before reconstruction. Unknown
power envelopes, changed evidence or a changed configuration require an
explicit evidence revision workflow (not yet implemented). Guarded reconstruction persists the reconstructing phase before writes, marks
the inventory with the recovery identity, establishes a conservative electrical
marker, and restores only missing/malformed containers while preserving
readable settings and incident files byte-for-byte. The deterministic targets
allow resumption after each atomic write. Unsupported/invalid readable payloads
still require an explicit review path; reconstruction never treats provisional
empty containers as resolved settings. Global settings review now prioritizes a compatible unresolved saved approval,
exposes complete checkpoint/restoration/incident snapshot and live candidates,
requires explicit replacement of an incompatible approval, and persists the
complete chosen settings before any register writes. The original incident
records remain untouched. Stopped mode requires the user to select a supported
mode manually; no implicit change. Guarded restoration persists settings_restoring before restricted masked
register writes, rechecks the approved scope and reconstructed peer evidence,
and verifies live settings before settings_verified. A restart can reuse the
same saved approval, skipping already matching registers. Neither peer retirement
nor startup release occurs in this phase. Retirement now persists a separate retiring phase, rechecks verified live
settings and deterministic peer baselines, archives the recognized incident
resolutions with original approvals preserved, retires old settings snapshots,
and persists obligations_reconciled. Unknown or differently scoped incidents
block retirement without discarding evidence. The inventory and global holds
remain active. Before retirement begins, an incompatible global approval can now be
explicitly replaced with complete current-mode settings; prior approvals and
original incident provenance remain durable. Verified value drift with compatible
scope reopens the same approval. Monotonic revision invalidates stale restore
and retirement previews. Before reconstruction starts, explicit evidence revision now archives the
previous snapshot and electrical proof, permits switch replacement in the same
controller/zone scope, and recovers lost readable settings or incident payloads
from the most recent archived copy. Divergent readable obligations or unknown
formats remain blocked rather than silently superseded. Compatible settings drift after retirement starts or completes can now reopen
verification without recreating retired obligations or changing resolution
receipts. The durable retirement_rechecking phase retains the resume phase and
invalidates stale previews; restart skips matching register writes. Incompatible late approvals can now be explicitly revised, preserving the
original retirement approval as the immutable basis for existing receipts and
retirement targets. New approvals are persisted before recheck, and repeated
changes retain all earlier decisions. Missing/malformed peers after reconstruction or completed retirement can now
be repaired from deterministic archived payloads, with independent durable
repair intent and new damage evidence. Partial retirement accepts only peers
whose required state is unambiguous. Explicit roll-forward can resolve ambiguous lost peers during retiring,
without claiming to know their prior state. It rechecks current approved
settings before every write, archives preimages and continuation intent,
completes the incident receipt before retiring either settings snapshot,
and resumes the original retirement. Active roll-forward now supports explicit recheck or incompatible settings
revision without rewriting peer intent, with a durable recheck hold and frozen
retirement receipt authority. Register restoration requires a reconstructed
matching electrical marker and unchanged peer observations. Nested safety repair
now breaks the dependency on settings verification when inventory/power is
lost during an active peer intent. It archives new damage before rebuilding the
manifest hold and conservative power marker, confirms physical prerequisites,
and preserves settings and original intent; nested receipts allow repeat loss
and invalidate stale previews. Known pending ON stays with startup. Next:
additional non-safety peer damage can now be explicitly added to an active
intent through immutable evidence revisions. The original targets, order and
settings approvals remain binding, and simultaneous safety damage can be
handled through the independent safety workflow before settings restoration.
A pending safety repair now supports successive explicit evidence revisions,
including additional safety targets and atomic non-safety damage extension of
the outer plan. Exact prior observations remain archived; current physical
prerequisites, unchanged readable peers and existing approval remain binding.
Explicit pre-reconstruction conflict review now retains both readable snapshots,
records the old/new digests, and exposes displaced checkpoint/legacy settings as
non-executable candidates. Incident changes are accepted only when all prior
unresolved obligations, archives, saved approvals, history and metadata are
preserved. Removed or changed approvals, unsupported evidence and conflicts
after reconstruction remain blocked. Next: non-monotonic incident conflict
resolution, late readable evidence/scope, lost global record recovery and final
archive/release, then native UI routing.
This remains a development-only increment without completion/retirement.

Provide an explicit recovery workflow that inventories all five critical files,
distinguishes missing, malformed, incompatible and inaccessible evidence, and
does not require another damaged journal to have already been repaired.
Use an independently durable recovery record when the ordinary incident journal
cannot be trusted. Preserve recoverable original bytes, valid surviving payloads
and identifiable obligations; persist approval and progress before side effects.
Refuse ambiguous identity or unsupported formats until safely resolved; never
equate missing data with an empty journal. If data are genuinely lost, require
verified physical power/controller identity and fresh approval of complete zone
settings. Never silently create a new installation over an existing entry.
Retain existing read-back and atomic persistence safeguards.

Sequence: inventory and archive -> resolve known electrical obligations /
explicit manual restoration -> rebuild the required storage structures ->
reconcile approvals and select settings -> restore and verify -> retire only
resolved obligations -> normal or degraded operation as appropriate.

Acceptance: combinations of missing/corrupt power, checkpoint, restoration,
incidents and inventory; complete/partial interrupted initialization; total
loss; readable surviving obligations; unknown schema and mismatched identity;
storage unavailable or failing during repair; interruption at every durable
transition. Exercise representative combinations and a cross-journal fault
matrix using real HA Store. Demonstrate that repair dependencies do not form
a circular wait once the necessary physical and storage conditions are met.
No required manual deletion of .storage files or integration reinstall.

## Priority 4 — Finish native Repairs

Validated component-level flows: issue bridge and retry, inventory reconstruction,
incident journal reconstruction and follow-up review, conflicting/missing
settings selection, electrical journal reconstruction, switch identity repair.
These flows require extension where the three new priorities alter their scope.

Remaining: manual power confirmation (including no configured switch), interrupted
preparation and legacy-only obligations, safe handling of stopped operating
mode (never change mode implicitly), automatic classification and publication
of all actionable states, combined-damage and multi-incident UI integration.
Keep human-readable diagnostics when a physical prerequisite is absent.
Stale dialogs, issue dismissal and failed repair must never clear obligations.
Validate native flow serialization, translations (description XOR fix_flow),
actual frontend display, issue lifecycle and restart/unload behavior.

## Subsequent integration milestones

- Assemble config entry runtime, strict inventory lifecycle, trusted identity
  verification and HA switch/service adapters; wire recovery and Repairs
  lifecycle, passive observations, optional notifications and persisted statistics.
- Build a six-zone Modbus TCP Flexa simulator and system tests with fault injection,
  real HA services and lifecycle, normal traffic measurement and recovery timings.
- Validate on the actual Flexa hardware only after explicit user approval; prepare
  migration, documentation and release review before any merge to main.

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

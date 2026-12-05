"""Independent durable capture of global-recovery evidence.

Archival and electrical confirmation do not alone grant permission to replace
a journal, send ON/OFF, or restore settings. The owning startup/power locks
serialize all operations.
"""
import base64
from contextlib import nullcontext
from uuid import uuid4, UUID

from .global_recovery_diagnosis import (
    GlobalRecoveryInspector, JournalObservation, diagnosis_token,
    MAX_DIAGNOSTIC_BYTES,
)
from .journal_inventory import JOURNALS
from .repair_settings import RepairError
from .verified_store import StorageError


# Limit the inline archive's aggregate size, not only individual file reads.
# Larger evidence needs a separate streaming archival implementation.
MAX_INLINE_ARCHIVE_BYTES = 8 * 1024 * 1024
MAX_EVIDENCE_REVISIONS = 64
PEER_REPAIR_PHASES = ("reconstructed", "settings_approved", "settings_restoring",
                      "settings_verified", "retiring", "obligations_reconciled",
                      "retirement_rechecking")


def capture_evidence(diagnosis):
    return [{"name": j.name, "status": j.status, "detail": j.detail,
             "digest": j.digest, "bytes": None if j.raw is None else
             base64.b64encode(j.raw).decode("ascii")} for j in diagnosis.journals]


DAMAGE_PEERS = ("checkpoint", "restoration", "incidents")
SAFETY_PEERS = ("inventory", "power")
ALL_PEERS = ("inventory", *JOURNALS)


def safety_preimages(safety):
    """Latest observation and union of explicitly selected safety targets."""
    selected = set(safety["names"])
    latest = safety["evidence"]
    for revision in safety.get("revisions", []):
        selected.update(name for name in revision["changed"] if name in SAFETY_PEERS)
        latest = revision["evidence"]
    return tuple(name for name in SAFETY_PEERS if name in selected), {
        j["name"]: j for j in latest}



def active_peer_preimages(active):
    """Overlay only explicitly revised damage; preserve the original archive."""
    original = {j["name"]: j for j in active["evidence"]}
    for revision in active.get("damage_revisions", []):
        original.update({j["name"]: j for j in revision["evidence"]
                         if j["name"] in revision["names"]})
    return original


def latest_readable_peer(record, name):
    """Last readable archived observation, including superseded evidence."""
    for snapshot in (record, *reversed(record.get("evidence_history", []))):
        item = next(j for j in snapshot["evidence"] if j["name"] == name)
        if item["status"] == "readable":
            return item
    return None


class GlobalRecoveryRecord:
    def __init__(self, startup):
        self.startup = startup
        self.inspector = GlobalRecoveryInspector(startup)
        self.store = startup.inventory._store("global_recovery")

    def _validate(self, data):
        if not isinstance(data, dict):
            raise ValueError("Invalid global recovery record")
        history = data.get("evidence_history", [])
        if not isinstance(history, list) or len(history) > MAX_EVIDENCE_REVISIONS:
            raise ValueError("Invalid global evidence history")
        current = {key: value for key, value in data.items()
                   if key not in ("evidence_history", "peer_repair", "peer_repair_history",
                                  "peer_settings_recheck")}
        self._validate_snapshot(current)
        total = 0
        previous_readable = {}
        for snapshot in [*history, current]:
            if snapshot is not current:
                if (not isinstance(snapshot, dict) or "evidence_history" in snapshot
                        or snapshot.get("recovery_id") != current["recovery_id"]
                        or snapshot.get("phase") not in ("archived", "power_confirmed")
                        or "settings_revision" in snapshot or "settings_history" in snapshot):
                    raise ValueError("Invalid historical evidence revision")
                self._validate_snapshot(snapshot)
                if snapshot["scope"]["zones"] != current["scope"]["zones"]:
                    raise ValueError("Historical zone scope mismatch")
            for decision in snapshot.get("conflict_review", []):
                name = decision["name"]
                if previous_readable.get(name) != decision["previous_digest"]:
                    raise ValueError("Conflict review lacks prior readable evidence")
            for item in snapshot["evidence"]:
                if item["status"] == "readable":
                    previous_readable[item["name"]] = item["digest"]
            total += sum(len(base64.b64decode(j["bytes"], validate=True))
                         for j in snapshot["evidence"] if j["bytes"] is not None)
            if total > MAX_INLINE_ARCHIVE_BYTES:
                raise ValueError("Cumulative archive size exceeded")
        repairs = data.get("peer_repair_history", [])
        if not isinstance(repairs, list) or len(repairs) > MAX_EVIDENCE_REVISIONS:
            raise ValueError("Invalid peer repair history")
        active = data.get("peer_repair")
        if "peer_repair" in data and active is None:
            raise ValueError("Invalid active peer repair")
        if "peer_settings_recheck" in data and (
                data["peer_settings_recheck"] is not True or not isinstance(active, dict)
                or "advance" not in active or current["phase"] != "retiring"):
            raise ValueError("Invalid active peer settings recheck")
        for entry in [*repairs, *([] if active is None else [active])]:
            completed = entry is not active
            fields = {"phase", "token", "evidence"}
            if not isinstance(entry, dict) or set(entry) - {
                    "advance", "safety_repairs", "safety_repair", "damage_revisions"} != (
                    fields | {"results"} if completed else fields):
                raise ValueError("Invalid peer repair evidence")
            if entry["phase"] not in PEER_REPAIR_PHASES or (
                    not completed and entry["phase"] != current["phase"]):
                raise ValueError("Invalid peer repair phase")
            self._validate_snapshot({"version": 1, "recovery_id": current["recovery_id"],
                "phase": "archived", "scope": current["scope"],
                "token": entry["token"], "evidence": entry["evidence"]})
            damaged = {j["name"] for j in entry["evidence"]
                       if j["status"] in ("missing", "malformed")}
            if not damaged:
                raise ValueError("Missing peer damage")
            advance = entry.get("advance", [])
            if "advance" in entry:
                if (entry["phase"] != "retiring" or not isinstance(advance, list)
                        or any(name not in ("incidents", "restoration", "checkpoint")
                               for name in advance)
                        or len(set(advance)) != len(advance)
                        or damaged.intersection(advance)
                        or any(j["status"] != "readable" for j in entry["evidence"]
                               if j["name"] in advance)):
                    raise ValueError("Invalid retirement continuation intent")
            revisions = entry.get("damage_revisions", [])
            if not isinstance(revisions, list) or len(revisions) > MAX_EVIDENCE_REVISIONS:
                raise ValueError("Invalid active damage history")
            effective = {j["name"]: j for j in entry["evidence"]}
            revised_names = set()
            for revision in revisions:
                if not isinstance(revision, dict) or set(revision) != {"token", "evidence", "names"}:
                    raise ValueError("Invalid active damage revision")
                self._validate_snapshot({"version": 1, "recovery_id": current["recovery_id"],
                    "phase": "archived", "scope": current["scope"],
                    "token": revision["token"], "evidence": revision["evidence"]})
                names = revision["names"]
                if (not isinstance(names, list) or not names
                        or names != [name for name in DAMAGE_PEERS if name in names]):
                    raise ValueError("Invalid active damage selection")
                for j in revision["evidence"]:
                    if j["name"] not in names:
                        continue
                    if (j["status"] not in ("missing", "malformed")
                            or (j["status"], j["digest"]) ==
                            (effective[j["name"]]["status"], effective[j["name"]]["digest"])):
                        raise ValueError("Unchanged or invalid active damage revision")
                    effective[j["name"]] = j
                revised_names.update(names)
                total += sum(len(base64.b64decode(j["bytes"], validate=True))
                             for j in revision["evidence"] if j["bytes"] is not None)
                if total > MAX_INLINE_ARCHIVE_BYTES:
                    raise ValueError("Cumulative archive size exceeded")
            if completed:
                results = entry["results"]
                if (not isinstance(results, dict) or set(results) != damaged | set(advance) | revised_names
                        or any(not isinstance(d, str) or len(d) != 64
                               or any(c not in "0123456789abcdef" for c in d)
                               for d in results.values())):
                    raise ValueError("Invalid peer repair result")
            total += sum(len(base64.b64decode(j["bytes"], validate=True))
                         for j in entry["evidence"] if j["bytes"] is not None)
            safety_history = entry.get("safety_repairs", [])
            if not isinstance(safety_history, list) or len(safety_history) > MAX_EVIDENCE_REVISIONS:
                raise ValueError("Invalid safety repair history")
            pending_safety = entry.get("safety_repair")
            if "safety_repair" in entry and (completed or not isinstance(pending_safety, dict)):
                raise ValueError("Invalid active safety repair")
            for safety in [*safety_history, *([] if pending_safety is None else [pending_safety])]:
                fields = {"token", "evidence", "names"}
                if not isinstance(safety, dict) or set(safety) - {"revisions"} != (
                        fields if safety is pending_safety else fields | {"results"}):
                    raise ValueError("Invalid safety repair evidence")
                self._validate_snapshot({"version": 1, "recovery_id": current["recovery_id"],
                    "phase": "archived", "scope": current["scope"],
                    "token": safety["token"], "evidence": safety["evidence"]})
                names = safety["names"]
                if (not isinstance(names, list) or not names
                        or any(name not in ("inventory", "power") for name in names)
                        or names != [name for name in ("inventory", "power") if name in names]
                        or any(j["status"] not in ("missing", "malformed")
                               for j in safety["evidence"] if j["name"] in names)):
                    raise ValueError("Invalid safety repair selection")
                safety_revisions = safety.get("revisions", [])
                if not isinstance(safety_revisions, list) or len(safety_revisions) > MAX_EVIDENCE_REVISIONS:
                    raise ValueError("Invalid safety revision history")
                previous = {j["name"]: j for j in safety["evidence"]}
                selected = set(names)
                for revision in safety_revisions:
                    if not isinstance(revision, dict) or set(revision) != {"token", "evidence", "changed"}:
                        raise ValueError("Invalid safety damage revision")
                    self._validate_snapshot({"version": 1, "recovery_id": current["recovery_id"],
                        "phase": "archived", "scope": current["scope"],
                        "token": revision["token"], "evidence": revision["evidence"]})
                    changed = revision["changed"]
                    if (not isinstance(changed, list) or not changed
                            or changed != [name for name in ALL_PEERS if name in changed]):
                        raise ValueError("Invalid safety revision selection")
                    for j in revision["evidence"]:
                        name = j["name"]
                        prior = previous[name]
                        if name in changed:
                            if (j["status"] not in ("missing", "malformed")
                                    or (j["status"], j["digest"], j["detail"]) ==
                                       (prior["status"], prior["digest"], prior["detail"])):
                                raise ValueError("Invalid new safety damage")
                        elif name not in selected and j != prior:
                            raise ValueError("Unplanned safety revision change")
                    selected.update(name for name in changed if name in SAFETY_PEERS)
                    previous = {j["name"]: j for j in revision["evidence"]}
                    total += sum(len(base64.b64decode(j["bytes"], validate=True))
                                 for j in revision["evidence"] if j["bytes"] is not None)
                    if total > MAX_INLINE_ARCHIVE_BYTES:
                        raise ValueError("Cumulative archive size exceeded")
                if safety is not pending_safety:
                    results = safety["results"]
                    if (not isinstance(results, dict) or set(results) != selected
                            or any(not isinstance(d, str) or len(d) != 64
                                   or any(c not in "0123456789abcdef" for c in d)
                                   for d in results.values())):
                        raise ValueError("Invalid safety repair results")
                total += sum(len(base64.b64decode(j["bytes"], validate=True))
                             for j in safety["evidence"] if j["bytes"] is not None)
            if total > MAX_INLINE_ARCHIVE_BYTES:
                raise ValueError("Cumulative archive size exceeded")
        return data

    def _validate_snapshot(self, data):
        fields = {"version", "recovery_id", "phase", "scope", "token", "evidence"}
        if not isinstance(data, dict) or set(data) - {"settings_history", "settings_revision", "retirement_resume_phase",
                "retirement_approval", "conflict_review"} not in (
                fields, fields | {"power_confirmation"},
                fields | {"power_confirmation", "settings_approval"}):
            raise ValueError("Invalid global recovery record")
        if type(data["version"]) is not int or data["version"] != 1:
            raise ValueError("Unsupported global recovery version")
        if (data["phase"] not in ("archived", "power_confirmed", "reconstructing",
                                  "reconstructed", "settings_approved", "settings_restoring",
                                  "settings_verified", "retiring", "obligations_reconciled", "retirement_rechecking",
                                  "releasing")
                or ("power_confirmation" in data) != (data["phase"] != "archived")
                or ("settings_approval" in data) != (data["phase"] in (
                    "settings_approved", "settings_restoring", "settings_verified",
                    "retiring", "obligations_reconciled", "retirement_rechecking", "releasing"))):
            raise ValueError("Unsupported global recovery phase")
        if (("retirement_resume_phase" in data) != (data["phase"] == "retirement_rechecking")
                or (data["phase"] == "retirement_rechecking" and
                    data["retirement_resume_phase"] not in ("retiring", "obligations_reconciled"))):
            raise ValueError("Invalid retirement recheck phase")
        if UUID(data["recovery_id"]).hex != data["recovery_id"]:
            raise ValueError("Invalid global recovery identity")
        scope = data["scope"]
        current = self.inspector.scope()
        if (not isinstance(scope, dict) or set(scope) != set(current)
                or scope["entry_id"] != current["entry_id"]
                or scope["controller_id"] != current["controller_id"]
                or not isinstance(scope["zones"], list) or not scope["zones"]
                or any(type(z) is not int or not 1 <= z <= 6 for z in scope["zones"])
                or len(set(scope["zones"])) != len(scope["zones"])
                or (scope["switch_id"] is not None and
                    (not isinstance(scope["switch_id"], str)
                     or not scope["switch_id"].startswith("switch.")
                     or len(scope["switch_id"]) <= 7))):
            raise ValueError("Global recovery identity mismatch")
        if not isinstance(data["evidence"], list):
            raise ValueError("Invalid global recovery evidence")
        observations = []
        total = 0
        for item in data["evidence"]:
            if not isinstance(item, dict) or set(item) != {
                    "name", "status", "detail", "digest", "bytes"}:
                raise ValueError("Invalid archived journal")
            status = item["status"]
            if status not in ("missing", "readable", "malformed",
                              "incompatible", "invalid_payload"):
                raise ValueError("Invalid archived journal status")
            if not isinstance(item["detail"], str) or not item["detail"]:
                raise ValueError("Invalid archived journal detail")
            raw = None
            if status == "missing":
                if item["bytes"] is not None or item["digest"] is not None:
                    raise ValueError("Absent file cannot contain evidence")
            else:
                encoded = item["bytes"]
                if not isinstance(encoded, str) or len(encoded) > (
                        (MAX_DIAGNOSTIC_BYTES + 2) // 3 * 4):
                    raise ValueError("Invalid or oversized archived bytes")
                raw = base64.b64decode(encoded, validate=True)
                total += len(raw)
                if len(raw) > MAX_DIAGNOSTIC_BYTES or total > MAX_INLINE_ARCHIVE_BYTES:
                    raise ValueError("Archive size exceeded")
            observation = JournalObservation(item["name"], status, item["detail"], raw)
            if observation.digest != item["digest"]:
                raise ValueError("Archived bytes differ from digest")
            observations.append(observation)
        if tuple(j.name for j in observations) != ("inventory", *JOURNALS):
            raise ValueError("Incomplete archived journal set")
        if diagnosis_token(scope, observations) != data["token"]:
            raise ValueError("Global recovery evidence token mismatch")
        if "conflict_review" in data:
            decisions = data["conflict_review"]
            if not isinstance(decisions, list) or not decisions:
                raise ValueError("Invalid conflict review")
            seen = set()
            by_name = {item["name"]: item for item in data["evidence"]}
            for decision in decisions:
                if (not isinstance(decision, dict) or set(decision) != {
                        "name", "previous_digest", "current_digest"}
                        or decision["name"] not in DAMAGE_PEERS
                        or decision["name"] in seen):
                    raise ValueError("Invalid conflict decision")
                name = decision["name"]
                seen.add(name)
                prior = decision["previous_digest"]
                if (not isinstance(prior, str) or len(prior) != 64
                        or any(c not in "0123456789abcdef" for c in prior)
                        or by_name[name]["status"] != "readable"
                        or decision["current_digest"] != by_name[name]["digest"]
                        or prior == decision["current_digest"]):
                    raise ValueError("Invalid conflict evidence digests")
        if data["phase"] != "archived":
            proof = data["power_confirmation"]
            if (not isinstance(proof, dict) or set(proof) != {
                    "switch_id", "state", "present_zones", "mode", "power_digest"}
                    or proof["switch_id"] != scope["switch_id"]
                    or proof["state"] != ("manual" if scope["switch_id"] is None else "on")
                    or not isinstance(proof["present_zones"], list)
                    or any(type(z) is not int or not 1 <= z <= 6 for z in proof["present_zones"])
                    or proof["present_zones"] != sorted(set(proof["present_zones"]))
                    or not set(scope["zones"]) <= set(proof["present_zones"])
                    or type(proof["mode"]) is not int or proof["mode"] not in (0, 1, 3, 4)
                    or (proof["power_digest"] is not None and (
                        not isinstance(proof["power_digest"], str)
                        or len(proof["power_digest"]) != 64
                        or any(c not in "0123456789abcdef" for c in proof["power_digest"])))):
                raise ValueError("Invalid global electrical confirmation")
        if data["phase"] in ("settings_approved", "settings_restoring", "settings_verified",
                             "retiring", "obligations_reconciled", "retirement_rechecking", "releasing"):
            self._validate_approval(data["settings_approval"], scope)
        revision = data.get("settings_revision", 0)
        history = data.get("settings_history", [])
        if (type(revision) is not int or revision < 0 or not isinstance(history, list)
                or ("settings_revision" in data) != ("settings_history" in data)
                or revision < len(history)
                or (revision and "settings_approval" not in data)):
            raise ValueError("Invalid global settings revision")
        for item in history:
            if (not isinstance(item, dict) or set(item) != {"revision", "phase", "approval"}
                    or type(item["revision"]) is not int
                    or not 0 <= item["revision"] < revision
                    or item["phase"] not in ("settings_approved", "settings_restoring", "settings_verified",
                                              "retiring", "obligations_reconciled", "retirement_rechecking")):
                raise ValueError("Invalid previous global approval")
            self._validate_approval(item["approval"], scope)
        revisions = [item["revision"] for item in history]
        if revisions != sorted(set(revisions)):
            raise ValueError("Invalid global approval history order")
        late_history = [item for item in history if item["phase"] in (
            "retiring", "obligations_reconciled", "retirement_rechecking")]
        if ("retirement_approval" in data) != bool(late_history):
            raise ValueError("Missing or unexpected frozen retirement approval")
        if late_history:
            if (data["phase"] not in ("retiring", "obligations_reconciled", "retirement_rechecking", "releasing")
                    or data["retirement_approval"] != late_history[0]["approval"]):
                raise ValueError("Invalid frozen retirement approval")
            self._validate_approval(data["retirement_approval"], scope)
        return data

    def _validate_approval(self, approval, scope):
        if not isinstance(approval, dict) or set(approval) != {
                "mode", "settings", "source", "previous_incident", "reapproved"}:
            raise ValueError("Invalid global settings approval")
        _, settings = self.startup.incidents._decode_repair(approval)
        if tuple(z.zone for z in settings) != tuple(sorted(scope["zones"])):
            raise ValueError("Incomplete global settings approval")
        if (not isinstance(approval["source"], str) or not approval["source"]
                or type(approval["reapproved"]) is not bool
                or (approval["previous_incident"] is not None and
                    (not isinstance(approval["previous_incident"], str)
                     or not approval["previous_incident"]))
                or (approval["reapproved"] and approval["previous_incident"] is None)):
            raise ValueError("Invalid global approval provenance")

    async def load(self, *, allow_peer_repair=False):
        """Read a fresh disk snapshot; absent means no independent record yet."""
        data = await self.store.async_load()
        if data is None:
            return None
        try:
            self._validate(data)
        except (ValueError, KeyError, TypeError, AttributeError) as err:
            raise StorageError("Invalid global recovery record") from err
        if "peer_repair" in data and not allow_peer_repair:
            raise RepairError("Complete the active global peer repair first")
        return data

    async def save_power_confirmation(self, expected, proof):
        """Internal CAS; caller holds startup/power locks and verified hardware."""
        if expected["phase"] != "archived" or await self.load() != expected:
            raise RepairError("Global recovery phase changed")
        updated = {**expected, "phase": "power_confirmed", "power_confirmation": proof}
        self._validate(updated)
        # Compare-and-save against the original persisted payload, not a cache.
        await self.store.async_save(updated)
        if await self.load() != updated:
            raise StorageError("Global electrical confirmation unverified")
        return updated

    async def advance_reconstruction(self, expected, phase):
        """Internal durable phase transition, under the shared repair locks."""
        transitions = {"power_confirmed": "reconstructing",
                       "reconstructing": "reconstructed"}
        if transitions.get(expected["phase"]) != phase or await self.load() != expected:
            raise RepairError("Global reconstruction phase changed")
        updated = {**expected, "phase": phase}
        self._validate(updated)
        await self.store.async_save(updated)
        if await self.load() != updated:
            raise StorageError("Global reconstruction phase unverified")
        return updated

    async def save_settings_approval(self, expected, approval):
        """Persist the complete choice before any register restoration."""
        if expected["phase"] != "reconstructed" or await self.load() != expected:
            raise RepairError("Global settings approval phase changed")
        updated = {**expected, "phase": "settings_approved", "settings_approval": approval}
        self._validate(updated)
        await self.store.async_save(updated)
        if await self.load() != updated:
            raise StorageError("Global settings approval unverified")
        return updated

    async def advance_settings_restoration(self, expected, phase):
        """Internal transition under exclusive repair ownership."""
        transitions = {"settings_approved": "settings_restoring",
                       "settings_restoring": "settings_verified"}
        if transitions.get(expected["phase"]) != phase or await self.load() != expected:
            raise RepairError("Global settings restoration phase changed")
        updated = {**expected, "phase": phase}
        self._validate(updated)
        await self.store.async_save(updated)
        if await self.load() != updated:
            raise StorageError("Global settings restoration phase unverified")
        return updated

    async def revise_settings_approval(self, expected, approval, *, replace=False):
        """Atomically archive the old approval, or reopen a verified drift."""
        if (expected["phase"] not in ("settings_approved", "settings_restoring", "settings_verified")
                or await self.load() != expected):
            raise RepairError("Global settings revision changed")
        previous = expected["settings_approval"]
        if replace is not True and (expected["phase"] != "settings_verified" or approval != previous):
            raise RepairError("Invalid global settings reopening")
        revision = expected.get("settings_revision", 0)
        history = list(expected.get("settings_history", []))
        if replace is True:
            history.append({"revision": revision, "phase": expected["phase"],
                            "approval": previous})
        updated = {**expected, "phase": "settings_approved", "settings_approval": approval,
                   "settings_revision": revision + 1, "settings_history": history}
        self._validate(updated)
        await self.store.async_save(updated)
        if await self.load() != updated:
            raise StorageError("Global settings revision unverified")
        return updated

    async def begin_retirement_recheck(self, expected):
        if (expected["phase"] not in ("retiring", "obligations_reconciled")
                or await self.load() != expected):
            raise RepairError("Retirement recheck phase changed")
        updated = {**expected, "phase": "retirement_rechecking",
                   "retirement_resume_phase": expected["phase"],
                   "settings_revision": expected.get("settings_revision", 0) + 1,
                   "settings_history": expected.get("settings_history", [])}
        self._validate(updated)
        await self.store.async_save(updated)
        if await self.load() != updated:
            raise StorageError("Retirement recheck intent unverified")
        return updated

    async def revise_retirement_approval(self, expected, approval):
        """Freeze prior receipt authority and persist a new settings approval."""
        if (expected["phase"] not in ("retiring", "obligations_reconciled", "retirement_rechecking")
                or await self.load() != expected):
            raise RepairError("Retirement approval revision changed")
        revision = expected.get("settings_revision", 0)
        history = list(expected.get("settings_history", []))
        history.append({"revision": revision, "phase": expected["phase"],
                        "approval": expected["settings_approval"]})
        updated = {**expected, "phase": "retirement_rechecking",
                   "retirement_resume_phase": expected.get("retirement_resume_phase", expected["phase"]),
                   "retirement_approval": expected.get("retirement_approval", expected["settings_approval"]),
                   "settings_approval": approval, "settings_revision": revision + 1,
                   "settings_history": history}
        self._validate(updated)
        await self.store.async_save(updated)
        if await self.load() != updated:
            raise StorageError("Retirement approval revision unverified")
        return updated

    async def finish_retirement_recheck(self, expected):
        if expected["phase"] != "retirement_rechecking" or await self.load() != expected:
            raise RepairError("Retirement recheck phase changed")
        updated = dict(expected)
        updated["phase"] = updated.pop("retirement_resume_phase")
        self._validate(updated)
        await self.store.async_save(updated)
        if await self.load() != updated:
            raise StorageError("Retirement recheck completion unverified")
        return updated

    async def advance_retirement(self, expected, phase):
        """Internal transition under exclusive repair ownership."""
        transitions = {"settings_verified": "retiring",
                       "retiring": "obligations_reconciled"}
        if transitions.get(expected["phase"]) != phase or await self.load() != expected:
            raise RepairError("Global retirement phase changed")
        updated = {**expected, "phase": phase}
        self._validate(updated)
        await self.store.async_save(updated)
        if await self.load() != updated:
            raise StorageError("Global retirement phase unverified")
        return updated

    async def begin_release(self, expected):
        """Freeze final verified evidence before releasing either hold."""
        if expected["phase"] != "obligations_reconciled" or await self.load() != expected:
            raise RepairError("Global release phase changed")
        updated = {**expected, "phase": "releasing"}
        self._validate(updated)
        strict = self.startup.inventory._store("global_recovery", require_existing=True)
        await strict.replace_payload(updated, expected=expected)
        if await self.load() != updated:
            raise StorageError("Global release intent unverified")
        return updated

    async def begin_peer_repair(self, expected, diagnosis, *, advance=None):
        if (expected["phase"] not in PEER_REPAIR_PHASES
                or "peer_repair" in expected
                or await self.load(allow_peer_repair=True) != expected
                or diagnosis.token is None):
            raise RepairError("Global peer repair state changed")
        updated = {**expected, "peer_repair": {"phase": expected["phase"],
                   "token": diagnosis.token, "evidence": capture_evidence(diagnosis)}}
        if advance is not None:
            updated["peer_repair"]["advance"] = list(advance)
        try:
            self._validate(updated)
        except ValueError as err:
            raise RepairError("Peer repair archive bounds or format exceeded") from err
        await self.store.async_save(updated)
        if await self.load(allow_peer_repair=True) != updated:
            raise StorageError("Peer repair intent unverified")
        return updated

    async def revise_active_damage(self, expected, diagnosis, names):
        """Extend the active plan, never replace its original evidence."""
        active = expected.get("peer_repair")
        if (not isinstance(active, dict) or "safety_repair" in active
                or diagnosis.token is None
                or await self.load(allow_peer_repair=True) != expected):
            raise RepairError("Active damage revision changed")
        revision = {"token": diagnosis.token, "names": list(names),
                    "evidence": capture_evidence(diagnosis)}
        updated = {**expected, "peer_repair": {**active, "damage_revisions":
                   [*active.get("damage_revisions", []), revision]}}
        if "settings_approval" in updated:
            updated["settings_revision"] = expected.get("settings_revision", 0) + 1
            updated["settings_history"] = expected.get("settings_history", [])
        try:
            self._validate(updated)
        except ValueError as err:
            raise RepairError("Active damage archive bounds or format exceeded") from err
        await self.store.async_save(updated)
        if await self.load(allow_peer_repair=True) != updated:
            raise StorageError("Active damage revision unverified")
        return updated

    async def begin_safety_repair(self, expected, diagnosis, names):
        """Archive new safety-journal damage without replacing the active intent."""
        active = expected.get("peer_repair")
        if (not isinstance(active, dict) or "safety_repair" in active
                or diagnosis.token is None
                or await self.load(allow_peer_repair=True) != expected):
            raise RepairError("Active safety repair state changed")
        updated = {**expected, "peer_repair": {**active, "safety_repair": {
            "token": diagnosis.token, "names": list(names),
            "evidence": capture_evidence(diagnosis)}}}
        try:
            self._validate(updated)
        except ValueError as err:
            raise RepairError("Safety repair archive bounds or format exceeded") from err
        await self.store.async_save(updated)
        if await self.load(allow_peer_repair=True) != updated:
            raise StorageError("Safety repair intent unverified")
        return updated

    async def revise_safety_repair(self, expected, diagnosis, changed, non_safety):
        """Keep all prior safety preimages and extend the same pending intent."""
        active = expected.get("peer_repair", {})
        pending = active.get("safety_repair")
        if (not isinstance(pending, dict) or diagnosis.token is None
                or await self.load(allow_peer_repair=True) != expected):
            raise RepairError("Active safety revision changed")
        captured = capture_evidence(diagnosis)
        revision = {"token": diagnosis.token, "evidence": captured,
                    "changed": list(changed)}
        peer = {**active, "safety_repair": {**pending, "revisions":
                [*pending.get("revisions", []), revision]}}
        # Non-safety damage becomes part of the outer plan atomically with
        # the safety revision, so neither workflow waits for the other.
        if non_safety:
            peer["damage_revisions"] = [*active.get("damage_revisions", []),
                {"token": diagnosis.token, "evidence": captured, "names": list(non_safety)}]
        updated = {**expected, "peer_repair": peer}
        if "settings_approval" in updated:
            updated["settings_revision"] = expected.get("settings_revision", 0) + 1
            updated["settings_history"] = expected.get("settings_history", [])
        try:
            self._validate(updated)
        except ValueError as err:
            raise RepairError("Safety revision archive bounds or format exceeded") from err
        await self.store.async_save(updated)
        if await self.load(allow_peer_repair=True) != updated:
            raise StorageError("Safety revision unverified")
        return updated

    async def finish_safety_repair(self, expected, results):
        active = expected.get("peer_repair", {})
        if ("safety_repair" not in active
                or await self.load(allow_peer_repair=True) != expected):
            raise RepairError("Active safety repair state changed")
        peer = dict(active)
        evidence = peer.pop("safety_repair")
        peer["safety_repairs"] = [*peer.get("safety_repairs", []), {**evidence, "results": results}]
        updated = {**expected, "peer_repair": peer}
        if "settings_approval" in updated:
            updated["settings_revision"] = expected.get("settings_revision", 0) + 1
            updated["settings_history"] = expected.get("settings_history", [])
        self._validate(updated)
        await self.store.async_save(updated)
        if await self.load(allow_peer_repair=True) != updated:
            raise StorageError("Safety repair completion unverified")
        return updated

    async def begin_peer_settings_recheck(self, expected, approval, *, replace=False):
        """Keep the original peer intent and freeze its retirement receipt."""
        if (expected["phase"] != "retiring" or "advance" not in expected.get("peer_repair", {})
                or "safety_repair" in expected.get("peer_repair", {})
                or await self.load(allow_peer_repair=True) != expected):
            raise RepairError("Active retirement continuation changed")
        previous = expected["settings_approval"]
        if replace is not True and approval != previous:
            raise RepairError("Existing approval must be preserved")
        revision = expected.get("settings_revision", 0)
        history = list(expected.get("settings_history", []))
        updated = {**expected, "peer_settings_recheck": True,
                   "settings_revision": revision + 1, "settings_history": history,
                   "settings_approval": approval}
        if replace is True:
            history.append({"revision": revision, "phase": "retiring", "approval": previous})
            updated["retirement_approval"] = expected.get("retirement_approval", previous)
        self._validate(updated)
        await self.store.async_save(updated)
        if await self.load(allow_peer_repair=True) != updated:
            raise StorageError("Active peer settings approval unverified")
        return updated

    async def finish_peer_settings_recheck(self, expected):
        if (expected.get("peer_settings_recheck") is not True
                or "safety_repair" in expected.get("peer_repair", {})
                or await self.load(allow_peer_repair=True) != expected):
            raise RepairError("Active peer settings recheck changed")
        updated = dict(expected)
        del updated["peer_settings_recheck"]
        self._validate(updated)
        await self.store.async_save(updated)
        if await self.load(allow_peer_repair=True) != updated:
            raise StorageError("Active peer settings recheck unverified")
        return updated

    async def finish_peer_repair(self, expected, results):
        if ("peer_settings_recheck" in expected or "peer_repair" not in expected
                or "safety_repair" in expected.get("peer_repair", {})
                or await self.load(allow_peer_repair=True) != expected):
            raise RepairError("Global peer repair state changed")
        updated = dict(expected)
        entry = updated.pop("peer_repair")
        updated["peer_repair_history"] = [*expected.get("peer_repair_history", []),
                                          {**entry, "results": results}]
        if "settings_approval" in updated:
            updated["settings_revision"] = expected.get("settings_revision", 0) + 1
            updated["settings_history"] = expected.get("settings_history", [])
        self._validate(updated)
        await self.store.async_save(updated)
        if await self.load() != updated:
            raise StorageError("Peer repair completion unverified")
        return updated

    async def save_evidence_revision(self, expected, diagnosis, *, conflict_review=None):
        """Under startup/power locks: preserve prior snapshot before resetting proof."""
        if (expected["phase"] not in ("archived", "power_confirmed")
                or await self.load() != expected or diagnosis.token is None):
            raise RepairError("Global evidence revision changed")
        scope = self.inspector.scope()
        if any(scope[key] != expected["scope"][key]
               for key in ("entry_id", "controller_id", "zones")):
            raise RepairError("Changed controller or zone scope needs separate review")
        history = list(expected.get("evidence_history", []))
        history.append({key: value for key, value in expected.items()
                        if key != "evidence_history"})
        updated = {"version": 1, "recovery_id": expected["recovery_id"],
                   "phase": "archived", "scope": scope, "token": diagnosis.token,
                   "evidence": capture_evidence(diagnosis), "evidence_history": history}
        if conflict_review is not None:
            updated["conflict_review"] = list(conflict_review)
        try:
            self._validate(updated)
        except ValueError as err:
            raise RepairError("Evidence revision exceeds supported archive bounds or format") from err
        await self.store.async_save(updated)
        if await self.load() != updated:
            raise StorageError("Global evidence revision unverified")
        return updated

    async def archive(self, token, *, confirmed=False):
        if confirmed is not True or not isinstance(token, str):
            raise RepairError("Explicit archival confirmation required")
        power_lock = (nullcontext() if self.startup.power is None
                      else self.startup.power.lock)
        async with self.startup.lock, power_lock:
            # Even an invalid existing record must not be overwritten.
            if await self.load() is not None:
                raise RepairError("Global recovery already archived")
            diagnosis = await self.inspector.inspect_locked()
            if diagnosis.token is None or diagnosis.token != token:
                raise RepairError("Global recovery evidence changed or unavailable")
            if all(j.status == "readable" and j.detail not in (
                    "initializing", "inconsistent", "different_switch",
                    "different_switch_pending") for j in diagnosis.journals):
                raise RepairError("No global journal fault to archive")
            if sum(len(j.raw or b"") for j in diagnosis.journals) > MAX_INLINE_ARCHIVE_BYTES:
                raise RepairError("Global archive exceeds inline storage limit")
            record = {"version": 1, "recovery_id": uuid4().hex,
                      "phase": "archived", "scope": self.inspector.scope(),
                      "token": token, "evidence": capture_evidence(diagnosis)}
            self._validate(record)
            await self.store.async_save(record)
            if await self.load() != record:
                raise StorageError("Global recovery archive unconfirmed")
            return record

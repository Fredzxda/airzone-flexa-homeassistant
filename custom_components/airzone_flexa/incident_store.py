"""Durable incident identity and evidence, independent of HA runtime."""
import asyncio
import json
import uuid
from .intervention import Intervention
from .restoration import ZoneSettings, plan
from dataclasses import asdict


ELECTRICAL_REASONS = ("switch_changed", "invalid_power")
SETTINGS_KINDS = ("conflicting_settings", "missing_settings")


def deferrable_settings(record):
    return (record is not None and record["reason"] == "invalid_settings"
            and record["evidence"].get("kind") in SETTINGS_KINDS)


def clone(value):
    return json.loads(json.dumps(value, allow_nan=False))


class IncidentStore:
    def __init__(self, storage, *, controller_id):
        if not isinstance(controller_id, str) or not controller_id.strip():
            raise ValueError("Missing controller identity")
        self.storage = storage
        self.controller_id = controller_id
        self.lock = asyncio.Lock()

    async def _load(self):
        data = await self.storage.async_load()
        if data is None:
            return dict(version=1, controller_id=self.controller_id,
                        active=None, archives=[], repairs={})
        return self.validate_payload(data)

    def validate_payload(self, data):
        """Validate one already-read incident payload without storage access."""
        data = clone(data)
        if (type(data["version"]) is not int or data["version"] != 1
                or data["controller_id"] != self.controller_id):
            raise ValueError("Incident storage identity or version mismatch")
        revision = data.get("electrical_revision", 0)
        if type(revision) is not int or revision < 0:
            raise ValueError("Invalid electrical revision")
        if not isinstance(data["archives"], list):
            raise ValueError("Invalid archives")
        deferred = data.get("deferred", [])
        if not isinstance(deferred, list):
            raise ValueError("Invalid deferred incidents")
        unresolved = ([] if data["active"] is None else [data["active"]]) + deferred
        for record in [*data["archives"], *unresolved]:
            if (not isinstance(record["incident_id"], str) or not record["incident_id"]
                    or record["reason"] not in ("switch_changed", "invalid_settings", "invalid_power")
                    or not isinstance(record["evidence"], dict)):
                raise ValueError("Invalid incident record")
        # At present a single electrical owner may suspend one settings owner.
        # Settings repairs share journals and cannot be independently replayed.
        if (len(deferred) > 1 or (deferred and (
                data["active"] is None or data["active"]["reason"] not in ELECTRICAL_REASONS
                or not deferrable_settings(deferred[0])))):
            raise ValueError("Invalid incident priority")
        unresolved_ids = [record["incident_id"] for record in unresolved]
        if len(set(unresolved_ids)) != len(unresolved_ids):
            raise ValueError("Duplicate unresolved incident")
        for record in unresolved:
            if any(item["incident_id"] == record["incident_id"] and item != record
                   for item in data["archives"]):
                raise ValueError("Unresolved incident differs from archive")
        repairs = data.setdefault("repairs", {})
        if not isinstance(repairs, dict):
            raise ValueError("Invalid repair records")
        ids = {record["incident_id"] for record in data["archives"]}
        ids.update(unresolved_ids)
        for incident_id, repair in repairs.items():
            if incident_id not in ids:
                raise ValueError("Orphan repair record")
            self._decode_repair(repair)
        history = data.get("approval_history", {})
        if not isinstance(history, dict):
            raise ValueError("Invalid approval history")
        for incident_id, previous in history.items():
            if incident_id not in repairs or not isinstance(previous, list) or not previous:
                raise ValueError("Orphan or invalid approval history")
            for old in previous:
                self._decode_repair(old)
        review = data.get("history_loss_review")
        if review is not None:
            if (not isinstance(review, str) or not any(
                    record["incident_id"] == review
                    and record["reason"] == "invalid_settings"
                    and record["evidence"].get("kind") == "incident_history_loss"
                    for record in data["archives"])):
                raise ValueError("Invalid history loss review")
        return clone(data)

    async def history_review_required(self):
        async with self.lock:
            return (await self._load()).get("history_loss_review") is not None

    async def begin_history_review(self, *, checkpoint, legacy):
        """Atomically exchange the history-loss hold for a settings incident."""
        async with self.lock:
            data = await self._load()
            review = data.get("history_loss_review")
            if review is None or data["active"] is not None:
                raise ValueError("History review unavailable")
            incident = Intervention("invalid_settings", uuid.uuid4().hex)
            data["active"] = dict(reason=incident.reason,
                incident_id=incident.incident_id,
                evidence=clone({"kind": "conflicting_settings",
                                "checkpoint": checkpoint, "legacy": legacy}))
            del data["history_loss_review"]
            await self.storage.async_save(data)
            return incident

    async def electrical_revision(self):
        async with self.lock:
            return (await self._load()).get("electrical_revision", 0)

    async def current_incident(self):
        async with self.lock:
            record = (await self._load())["active"]
            return None if record is None else Intervention(record["reason"], record["incident_id"])

    async def open(self, reason, evidence):
        if reason not in ("switch_changed", "invalid_settings", "invalid_power") or not isinstance(evidence, dict):
            raise ValueError("Invalid incident")
        evidence = clone(evidence)
        async with self.lock:
            data = await self._load()
            if data["active"] is not None:
                raise RuntimeError("Existing incident must be resolved first")
            incident = Intervention(reason, uuid.uuid4().hex)
            data["active"] = dict(reason=reason, incident_id=incident.incident_id, evidence=evidence)
            await self.storage.async_save(data)
            return incident

    async def open_electrical(self, reason, evidence):
        """Atomically suspend a known settings repair, without changing its approval.

        Caller holds the exclusive startup/power repair session. Never preempt
        an independent electrical incident or an unrecognized settings incident.
        """
        if reason not in ELECTRICAL_REASONS or not isinstance(evidence, dict):
            raise ValueError("Electrical incident required")
        evidence = clone(evidence)
        async with self.lock:
            data = await self._load()
            active = data["active"]
            if active is not None:
                if not deferrable_settings(active) or data.get("deferred"):
                    raise RuntimeError("Separate incident must be resolved first")
                data["deferred"] = [active]
            incident = Intervention(reason, uuid.uuid4().hex)
            data["active"] = dict(reason=reason, incident_id=incident.incident_id,
                                  evidence=evidence)
            # Invalidate outstanding settings previews, not durable approvals.
            data["electrical_revision"] = data.get("electrical_revision", 0) + 1
            await self.storage.async_save(data)
            return incident

    @staticmethod
    def _promote(data):
        deferred = data.pop("deferred", [])
        data["active"] = deferred[0] if deferred else None
        return bool(deferred)

    @staticmethod
    def _require(data, incident):
        record = data["active"]
        if record is None or Intervention(record["reason"], record["incident_id"]) != incident:
            raise ValueError("Stale intervention")
        return record

    async def archive(self, incident):
        async with self.lock:
            data = await self._load()
            record = self._require(data, incident)
            if not any(item["incident_id"] == incident.incident_id for item in data["archives"]):
                data["archives"].append(clone(record))
                await self.storage.async_save(data)

    @staticmethod
    def _decode_repair(record):
        if type(record["mode"]) is not int or record["mode"] not in (1, 3, 4):
            raise ValueError("Invalid repair mode")
        if not isinstance(record["settings"], list):
            raise ValueError("Invalid repair settings")
        settings = []
        for raw in record["settings"]:
            if not isinstance(raw, dict) or set(raw) != {"zone", "minimum", "maximum", "target", "state"} or any(type(v) is not int for v in raw.values()):
                raise ValueError("Invalid repair settings")
            settings.append(ZoneSettings(**raw))
        plan(settings)
        return record["mode"], tuple(settings)

    async def prepare_settings(self, incident, settings, *, mode, zones,
                               replace_expected=None, expected_revision=None):
        """Persist approved replacement before any register write."""
        settings = tuple(settings)
        if any(not isinstance(z, ZoneSettings) for z in settings):
            raise ValueError("Invalid repair settings")
        record = dict(mode=mode, settings=[asdict(z) for z in sorted(settings, key=lambda z: z.zone)])
        _, decoded = self._decode_repair(record)
        if tuple(z.zone for z in decoded) != tuple(sorted(set(zones))):
            raise ValueError("Incomplete configured-zone settings")
        async with self.lock:
            data = await self._load()
            active = self._require(data, incident)
            if incident.reason != "invalid_settings" or active not in data["archives"]:
                raise ValueError("Archived settings incident required")
            previous = data["repairs"].get(incident.incident_id)
            revision = len(data.get("approval_history", {}).get(incident.incident_id, []))
            if replace_expected is None:
                if previous is not None:
                    if previous == record:
                        return
                    raise ValueError("Existing approval requires explicit replacement")
            else:
                if (previous is None or self._decode_repair(previous) != replace_expected
                        or expected_revision != revision):
                    raise ValueError("Stale approval replacement")
                data.setdefault("approval_history", {}).setdefault(
                    incident.incident_id, []).append(clone(previous))
            data["repairs"][incident.incident_id] = record
            await self.storage.async_save(data)

    async def approval_revision(self, incident):
        async with self.lock:
            data = await self._load()
            self._require(data, incident)
            return len(data.get("approval_history", {}).get(incident.incident_id, []))

    async def prepared_settings(self, incident):
        async with self.lock:
            data = await self._load()
            self._require(data, incident)
            record = data["repairs"].get(incident.incident_id)
            return None if record is None else self._decode_repair(record)

    async def archive_checkpoint(self, incident, checkpoint):
        """Preserve exact original checkpoint before retirement."""
        if checkpoint is None:
            raise ValueError("Missing checkpoint evidence")
        checkpoint = clone(checkpoint)
        async with self.lock:
            data = await self._load()
            record = self._require(data, incident)
            if incident.reason != "invalid_settings" or record not in data["archives"]:
                raise ValueError("Archived settings incident required")
            archives = data.setdefault("checkpoint_evidence", {})
            if incident.incident_id in archives:
                if archives[incident.incident_id] != checkpoint:
                    raise RuntimeError("Checkpoint evidence changed")
                return
            archives[incident.incident_id] = checkpoint
            await self.storage.async_save(data)

    async def archive_legacy(self, incident, legacy):
        """Preserve exact original legacy before retirement."""
        if legacy is None:
            raise ValueError("Missing legacy evidence")
        legacy = clone(legacy)
        async with self.lock:
            data = await self._load()
            record = self._require(data, incident)
            if incident.reason != "invalid_settings" or record not in data["archives"]:
                raise ValueError("Archived settings incident required")
            archives = data.setdefault("legacy_evidence", {})
            if incident.incident_id in archives:
                if archives[incident.incident_id] != legacy:
                    raise RuntimeError("Checkpoint evidence changed")
                return
            archives[incident.incident_id] = legacy
            await self.storage.async_save(data)

    async def archive_power(self, incident, marker):
        marker = clone(marker)
        async with self.lock:
            data = await self._load()
            record = self._require(data, incident)
            if incident.reason != "switch_changed" or record not in data["archives"]:
                raise ValueError("Archived switch incident required")
            if record["evidence"].get("power_marker") != marker:
                raise ValueError("Power marker differs from incident evidence")
            evidence = data.setdefault("power_evidence", {})
            if incident.incident_id in evidence:
                if evidence[incident.incident_id] != marker:
                    raise RuntimeError("Power evidence changed")
                return
            evidence[incident.incident_id] = marker
            await self.storage.async_save(data)

    async def archived_power(self, incident):
        async with self.lock:
            data = await self._load()
            record = self._require(data, incident)
            marker = data.get("power_evidence", {}).get(incident.incident_id)
            if marker is None:
                return None
            if (incident.reason != "switch_changed" or record not in data["archives"]
                    or marker != record["evidence"].get("power_marker")):
                raise ValueError("Invalid archived power evidence")
            return clone(marker)

    async def finish_switch_repair(self, incident, *, checkpoint, legacy, verified=False):
        """Atomically hand remaining snapshots to a new explicit review."""
        if verified is not True or incident.reason != "switch_changed":
            raise ValueError("Verified switch repair required")
        async with self.lock:
            data = await self._load()
            record = self._require(data, incident)
            if (record not in data["archives"]
                    or data.get("power_evidence", {}).get(incident.incident_id)
                    != record["evidence"].get("power_marker")
                    or record["evidence"].get("power_marker") is None):
                raise ValueError("Archived electrical evidence required")
            if data.get("deferred"):
                self._promote(data)
                result = "incident"
            elif data.get("history_loss_review") is not None:
                data["active"] = None
                result = "incident_history_review"
            elif checkpoint is not None or legacy is not None:
                data["active"] = dict(reason="invalid_settings",
                    incident_id=uuid.uuid4().hex,
                    evidence=clone({"kind": "conflicting_settings",
                                    "checkpoint": checkpoint, "legacy": legacy}))
                result = "incident"
            else:
                data["active"] = None
                result = "switch_repaired"
            await self.storage.async_save(data)
            return result

    async def clear(self, incident, *, verified=False):
        if verified is not True:
            raise ValueError("Verified resolution required")
        async with self.lock:
            data = await self._load()
            record = self._require(data, incident)
            if record not in data["archives"]:
                raise RuntimeError("Original evidence not archived")
            self._promote(data)
            await self.storage.async_save(data)

    async def snapshot(self):
        async with self.lock:
            return await self._load()


def create_incident_store(hass, entry_id, *, controller_id, require_existing=False):
    from .verified_store import VerifiedStore
    return IncidentStore(VerifiedStore(hass, 1, f"airzone_flexa.{entry_id}.incidents",
                                       require_existing=require_existing),
                         controller_id=controller_id)

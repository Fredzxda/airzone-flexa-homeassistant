"""Read-only, independent examination of the five critical journals.

An observation is evidence, never authority to send a command or rewrite a
journal. Keep exact bytes internal; only statuses belong in a Repairs UI.
"""
import hashlib
import json
from contextlib import nullcontext
from dataclasses import dataclass, field

from .historical_settings import historical_settings
from .repair_settings import RepairError
from .restoration import ZoneSettings, plan
from .verified_store import CorruptJournalError, StorageError

MAX_DIAGNOSTIC_BYTES = 8 * 1024 * 1024


@dataclass(frozen=True)
class JournalObservation:
    name: str
    status: str
    detail: str
    raw: bytes | None = field(default=None, repr=False)
    pending_on: bool | None = None

    @property
    def digest(self):
        return None if self.raw is None else hashlib.sha256(self.raw).hexdigest()


@dataclass(frozen=True)
class GlobalRecoveryDiagnosis:
    journals: tuple[JournalObservation, ...]
    token: str | None

    @property
    def matching_pending_on(self):
        return next(j.pending_on for j in self.journals if j.name == "power")


class GlobalRecoveryInspector:
    def __init__(self, startup):
        self.startup = startup
        self.inventory = startup.inventory
        if self.inventory is None:
            raise ValueError("Strict journal inventory required")
        self.stores = {
            "inventory": self.inventory._store("inventory", require_existing=True),
            "power": startup.journal.store,
            "checkpoint": startup.checkpoints.store,
            "restoration": startup.legacy.store,
            "incidents": startup.incidents.storage,
        }
        if not all(s.require_existing for s in self.stores.values()):
            raise ValueError("Strict journal adapters required")

    def _classify(self, name, data):
        """Classify an already-read payload; never load another journal."""
        controller = self.inventory.controller_id
        switch = self.startup.journal.switch_id
        zones = self.startup.checkpoints.identity["zones"]
        if name == "inventory":
            if "controller_id" in data and data["controller_id"] != controller:
                return "incompatible", "foreign_controller", None
            if self.inventory.is_ready_manifest(data):
                return "readable", "ready", None
            kind = self.inventory.repairable_manifest_kind(data)
            if kind is not None:
                return "readable", kind, None
            return "incompatible", "unsupported_manifest", None
        if name == "power":
            if not {"pending", "switch_id"} <= set(data) or set(data) - {
                    "pending", "switch_id", "incoherent"}:
                return "invalid_payload", "invalid_power_structure", None
            pending, identity = data["pending"], data["switch_id"]
            incoherent = data.get("incoherent", False)
            if (type(pending) is not bool or type(incoherent) is not bool
                    or (pending and incoherent)
                    or (identity is None and (pending or incoherent))
                    or (identity is not None and (not isinstance(identity, str)
                        or not identity.startswith("switch.") or len(identity) <= 7))):
                return "invalid_payload", "invalid_power_state", None
            if identity != switch:
                return "readable", "different_switch_pending" if pending else "different_switch", False
            return "readable", ("pending_on" if pending else
                "incoherent" if incoherent else "clear"), pending
        if name == "checkpoint":
            if set(data) != {"checkpoint"}:
                return "invalid_payload", "invalid_checkpoint_structure", None
            saved = data["checkpoint"]
            if saved is None:
                return "readable", "empty", None
            if isinstance(saved, dict):
                if "controller_id" in saved and saved["controller_id"] != controller:
                    return "incompatible", "foreign_controller", None
                if "version" in saved and (type(saved["version"]) is not int
                                           or saved["version"] != 1):
                    return "incompatible", "unsupported_version", None
            historical = historical_settings(saved, controller_id=controller, zones=zones)
            return "readable", ("historical_switch" if historical.switch_id != switch
                                else "settings_present"), None
        if name == "restoration":
            if set(data) != {"settings"}:
                return "invalid_payload", "invalid_restoration_structure", None
            saved = data["settings"]
            if saved is None:
                return "readable", "empty", None
            if not isinstance(saved, list) or any(
                    not isinstance(z, dict) or set(z) != {
                        "zone", "minimum", "maximum", "target", "state"}
                    or any(type(v) is not int for v in z.values()) for z in saved):
                return "invalid_payload", "invalid_settings", None
            settings = tuple(ZoneSettings(**z) for z in saved)
            plan(settings)
            if tuple(sorted(z.zone for z in settings)) != tuple(sorted(zones)):
                return "incompatible", "zone_mismatch", None
            return "readable", "settings_present", None
        if "controller_id" in data and data["controller_id"] != controller:
            return "incompatible", "foreign_controller", None
        if "version" in data and (type(data["version"]) is not int or data["version"] != 1):
            return "incompatible", "unsupported_version", None
        checked = self.startup.incidents.validate_payload(data)
        return "readable", ("obligations_present" if checked["active"] is not None
            or checked.get("history_loss_review") else "no_active_incident"), None

    def _observe(self, name, store):
        # Read exactly once: both classification and digest describe the same
        # bytes. Bound diagnostic memory independently of normal journal reads.
        try:
            with store.path.open("rb") as stream:
                raw = stream.read(MAX_DIAGNOSTIC_BYTES + 1)
        except FileNotFoundError:
            return JournalObservation(name, "missing", "file_absent")
        except OSError:
            return JournalObservation(name, "inaccessible", "read_failed")
        if len(raw) > MAX_DIAGNOSTIC_BYTES:
            return JournalObservation(name, "oversized", "archive_limit_exceeded")
        try:
            data = store._decode(raw)
        except CorruptJournalError:
            return JournalObservation(name, "malformed", "invalid_json", raw)
        except StorageError:
            return JournalObservation(name, "incompatible", "unsupported_envelope", raw)
        try:
            status, detail, pending = self._classify(name, data)
        except (ValueError, KeyError, TypeError, AttributeError, OverflowError):
            return JournalObservation(name, "invalid_payload", "invalid_structure", raw)
        return JournalObservation(name, status, detail, raw, pending)

    def scope(self):
        return {"entry_id": self.inventory.entry_id,
                "controller_id": self.inventory.controller_id,
                "switch_id": self.startup.journal.switch_id,
                "zones": list(self.startup.checkpoints.identity["zones"])}

    async def inspect(self):
        power_lock = (nullcontext() if self.startup.power is None
                      else self.startup.power.lock)
        async with self.startup.lock, power_lock:
            return await self.inspect_locked()

    async def inspect_locked(self):
        """Caller holds startup and power locks; never release between archive checks."""
        manager = self.startup.manager
        if ("startup" not in manager.suspension_reasons
                or manager.maintenance_owner is not None):
            raise RepairError("Blocked startup required")
        await manager.drain()
        observations = []
        for name, store in self.stores.items():
            async with store.lock:
                observations.append(await store.hass.async_add_executor_job(
                    self._observe, name, store))
        token = None
        if all(j.status not in ("inaccessible", "oversized") for j in observations):
            token = diagnosis_token(self.scope(), observations)
        return GlobalRecoveryDiagnosis(tuple(observations), token)


def diagnosis_token(scope, observations):
    evidence = {**scope, "journals": [{"name": j.name, "status": j.status,
                "detail": j.detail, "digest": j.digest} for j in observations]}
    return hashlib.sha256(json.dumps(evidence, sort_keys=True,
        separators=(",", ":"), allow_nan=False).encode()).hexdigest()

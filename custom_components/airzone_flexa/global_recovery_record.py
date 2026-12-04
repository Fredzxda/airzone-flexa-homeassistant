"""Independent durable capture of global-recovery evidence.

This first phase never grants permission to replace a journal, send ON/OFF,
or restore settings. The owning startup/power locks serialize all operations.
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


class GlobalRecoveryRecord:
    def __init__(self, startup):
        self.startup = startup
        self.inspector = GlobalRecoveryInspector(startup)
        self.store = startup.inventory._store("global_recovery")

    def _validate(self, data):
        if not isinstance(data, dict) or set(data) != {
                "version", "recovery_id", "phase", "scope", "token", "evidence"}:
            raise ValueError("Invalid global recovery record")
        if type(data["version"]) is not int or data["version"] != 1:
            raise ValueError("Unsupported global recovery version")
        if data["phase"] != "archived":
            raise ValueError("Unsupported global recovery phase")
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
        return data

    async def load(self):
        """Read a fresh disk snapshot; absent means no independent record yet."""
        data = await self.store.async_load()
        if data is None:
            return None
        try:
            return self._validate(data)
        except (ValueError, KeyError, TypeError, AttributeError) as err:
            raise StorageError("Invalid global recovery record") from err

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
                      "token": token, "evidence": [
                          {"name": j.name, "status": j.status, "detail": j.detail,
                           "digest": j.digest, "bytes": None if j.raw is None else
                           base64.b64encode(j.raw).decode("ascii")}
                          for j in diagnosis.journals]}
            self._validate(record)
            await self.store.async_save(record)
            if await self.load() != record:
                raise StorageError("Global recovery archive unconfirmed")
            return record

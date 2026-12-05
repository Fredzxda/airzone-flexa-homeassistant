"""Critical journals: atomic HA writes with independent strict disk read-back.

Do not use Store.async_load here: HA may quarantine corrupt JSON and return None.
All access to these keys must go through the owning adapter, serialized by runtime.
"""
import asyncio
import json
import os
from pathlib import Path

from homeassistant.core import CoreState
from homeassistant.helpers.storage import Store
from .retry_fault import TransientRecoveryFailure

_UNKNOWN = object()


class StorageError(RuntimeError):
    """Critical persistence could not be established."""


class TemporaryStorageError(StorageError, TransientRecoveryFailure):
    """I/O unavailable or an attempted write left the previous payload intact."""


class MissingJournalError(StorageError):
    """An expected journal is absent, rather than unreadable."""


class CorruptJournalError(StorageError):
    """Malformed JSON bytes, not a filesystem or envelope error."""


def _unique_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate JSON key")
        result[key] = value
    return result


def _reject_constant(value):
    raise ValueError("Invalid JSON constant")


def _canonical(data):
    return json.dumps(data, sort_keys=True, allow_nan=False, separators=(",", ":"))


class VerifiedStore:
    """Keep the standard HA storage envelope, but never trust a cached save."""

    def __init__(self, hass, version, key, *, require_existing=False):
        self.hass = hass
        self.version = version
        self.key = key
        self.require_existing = require_existing
        self._store = Store(hass, version, key, atomic_writes=True)
        self.path = Path(self._store.path)
        self.lock = asyncio.Lock()

    def _read_raw(self):
        try:
            return self.path.read_bytes()
        except FileNotFoundError as err:
            if self.require_existing:
                raise MissingJournalError(f"Missing critical journal: {self.key}") from err
            return None
        except OSError as err:
            raise TemporaryStorageError(f"Unreadable critical journal: {self.key}") from err

    def _decode(self, raw):
        if raw is None:
            return None
        try:
            envelope = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_pairs,
                                  parse_constant=_reject_constant)
        except ValueError as err:
            raise CorruptJournalError(f"Malformed critical journal JSON: {self.key}") from err
        if (not isinstance(envelope, dict)
                or type(envelope.get("version")) is not int
                or envelope["version"] != self.version
                or type(envelope.get("minor_version", 1)) is not int
                or envelope.get("minor_version", 1) != 1
                or envelope.get("key") != self.key
                or not isinstance(envelope.get("data"), dict)):
            raise StorageError(f"Invalid critical journal envelope: {self.key}")
        return envelope["data"]

    def _read_disk(self):
        return self._decode(self._read_raw())

    def _corrupt_bytes(self):
        raw = self._read_raw()
        try:
            self._decode(raw)
        except CorruptJournalError:
            if len(raw) > 1024 * 1024:
                raise StorageError("Corrupt journal too large for inline archive")
            return raw
        raise StorageError(f"Journal no longer malformed: {self.key}")

    async def read_corrupt(self):
        async with self.lock:
            return await self.hass.async_add_executor_job(self._corrupt_bytes)

    async def replace_corrupt(self, data, *, expected):
        """Caller has durably archived exact bytes and approved replacement."""
        if not self.require_existing or not isinstance(expected, bytes):
            raise StorageError("Strict journal and original bytes required")
        async with self.lock:
            self.require_writable()
            actual = await self.hass.async_add_executor_job(self._corrupt_bytes)
            if actual != expected:
                raise StorageError(f"Corrupt journal changed: {self.key}")
            await self._save_payload(data)

    async def async_load(self):
        async with self.lock:
            return await self.hass.async_add_executor_job(self._read_disk)

    def require_writable(self):
        if self.hass.state in (CoreState.stopping, CoreState.final_write, CoreState.stopped):
            raise StorageError(f"Critical journal write refused during shutdown: {self.key}")

    async def _commit(self, snapshot, expected_json, previous_json):
        self.require_writable()
        await self._store.async_save(snapshot)
        actual = await self.hass.async_add_executor_job(self._read_disk)
        if actual is None or _canonical(actual) != expected_json:
            if (actual is not None and previous_json is not _UNKNOWN
                    and _canonical(actual) == previous_json):
                raise TemporaryStorageError(f"Critical journal unchanged after write: {self.key}")
            raise StorageError(f"Critical journal persistence not confirmed: {self.key}")
        self.require_writable()

    async def async_save(self, data):
        async with self.lock:
            self.require_writable()
            # Never overwrite unreadable evidence, even with a valid new payload.
            previous = await self.hass.async_add_executor_job(self._read_disk)
            await self._save_payload(data, previous_json=_canonical(previous))

    async def replace_payload(self, data, *, expected):
        """Explicit repair of a readable payload with compare-and-save."""
        if not self.require_existing or not isinstance(expected, dict):
            raise StorageError("Strict journal and original payload required")
        async with self.lock:
            self.require_writable()
            current = await self.hass.async_add_executor_job(self._read_disk)
            if _canonical(current) != _canonical(expected):
                raise StorageError(f"Journal evidence changed: {self.key}")
            await self._save_payload(data)

    async def create_missing(self, data):
        """Explicit repair primitive; never replaces an existing file."""
        if not self.require_existing:
            raise StorageError("Strict journal required")
        async with self.lock:
            self.require_writable()
            try:
                await self.hass.async_add_executor_job(self._read_disk)
            except MissingJournalError:
                await self._save_payload(data)
            else:
                raise StorageError(f"Journal already exists: {self.key}")

    def _remove_expected(self, expected):
        if _canonical(self._read_disk()) != _canonical(expected):
            raise StorageError(f"Journal evidence changed: {self.key}")
        try:
            self.path.unlink()
            # Persist removal of the active hold after the archive and
            # ready inventory have already been verified on disk.
            descriptor = os.open(self.path.parent, os.O_RDONLY)
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
        except OSError as err:
            raise TemporaryStorageError(f"Journal removal not confirmed: {self.key}") from err
        if self.path.exists():
            raise StorageError(f"Journal removal not confirmed: {self.key}")

    async def remove_expected(self, *, expected):
        """Remove only a verified, explicitly retired strict journal."""
        if not self.require_existing or not isinstance(expected, dict):
            raise StorageError("Strict journal and original payload required")
        async with self.lock:
            self.require_writable()
            task = asyncio.ensure_future(self.hass.async_add_executor_job(
                self._remove_expected, expected))
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                while not task.done():
                    try:
                        await asyncio.shield(task)
                    except asyncio.CancelledError:
                        continue
                    except Exception:
                        break
                if not task.cancelled():
                    task.exception()
                raise

    async def _save_payload(self, data, *, previous_json=_UNKNOWN):
        if not isinstance(data, dict):
            raise StorageError("Critical journal payload must be a mapping")
        try:
            expected_json = _canonical(data)
            snapshot = json.loads(expected_json)
        except (TypeError, ValueError) as err:
            raise StorageError(f"Invalid critical journal payload: {self.key}") from err
        # Finish an already-started disk commit before releasing the lock on
        # cancellation. The caller still receives cancellation, never success.
        task = asyncio.create_task(self._commit(snapshot, expected_json, previous_json))
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            while not task.done():
                try:
                    await asyncio.shield(task)
                except asyncio.CancelledError:
                    continue
                except Exception:
                    break
            if not task.cancelled():
                task.exception()
            raise

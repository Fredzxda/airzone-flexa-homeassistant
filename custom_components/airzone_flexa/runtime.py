"""Single config-entry owner of transport, persistence and recovery lifecycle."""
import asyncio
import logging
from contextlib import AsyncExitStack
from dataclasses import dataclass
from datetime import datetime
from zoneinfo import ZoneInfo

from .automatic_recovery import AutomaticRecovery
from .absence_recovery import AbsenceRecovery
from .command_manager import CommandManager
from .confirmed_settings import ConfirmedSettings
from .clock_sync import DailyClockSync
from .confirmed_store import ConfirmedStore
from .durable_recovery import DurableRecovery
from .durable_startup import DurableStartup
from .journal_inventory import JournalInventory
from .installation import binding_valid
from .maintenance import MaintenanceExecutor
from .modbus_client import async_close_transport
from .poller import Poller
from .registers import (SYSTEM_MODE, SYSTEM_CLOCK, ZONE_PRESENCE, ZONE_STATE, ZONE_TARGET,
                        ZONE_CURRENT, ZONE_MIN, ZONE_MAX, MODE_MASK,
                        zone_address, presence_mask)
from homeassistant.exceptions import HomeAssistantError
from homeassistant.core import HassJob
from .power import PowerController
from .power_switch import EntityPowerSwitch
from .presence import PresenceTracker
from .presence_lifecycle import PresenceLifecycle
from .presence_store import create_presence_store
from .read_mode import (READ_BURST, READ_MODES, DEFAULT_TRANSPORT, TRANSPORT_MODES,
                        DEFAULT_GAP_MS, normalize_gap_ms, DEFAULT_BACKEND, MODBUS_BACKENDS)
from .repairs import RepairsBridge, TERMINAL
from .statistics_store import StatisticsStore
from .switch_health import SwitchHealth
from .switch_reconciliation import SwitchReconciliation
from .supervision import TransitionNotifications

_LOGGER = logging.getLogger(__name__)
# Explicit all-absent recovery only: bounded last confirmed settings.
# Ordinary and automatic snapshot freshness is unchanged (2 x fast interval).
MANUAL_ABSENCE_SETTINGS_MAX_AGE = 15 * 60


@dataclass(frozen=True)
class RuntimeConfig:
    controller_id: str
    host: str
    zones: tuple[int, ...]
    switch_id: str | None = None
    port: int = 502
    device_id: int = 1
    read_mode: str = READ_BURST
    transport_mode: str = DEFAULT_TRANSPORT
    detailed_diagnostics: bool = False
    inter_operation_delay_ms: int = DEFAULT_GAP_MS
    modbus_backend: str = DEFAULT_BACKEND
    read_only_fc04: bool = False

    def __post_init__(self):
        if (type(self.inter_operation_delay_ms) is not int
                or normalize_gap_ms(self.inter_operation_delay_ms) != self.inter_operation_delay_ms):
            raise ValueError("Invalid Modbus inter-operation delay")
        if (not isinstance(self.controller_id, str) or not self.controller_id.strip()
                or not isinstance(self.host, str) or not self.host.strip()
                or not isinstance(self.zones, tuple) or not self.zones
                or any(type(z) is not int or not 1 <= z <= 6 for z in self.zones)
                or self.zones != tuple(sorted(set(self.zones)))
                or type(self.port) is not int or not 1 <= self.port <= 65535
                or type(self.device_id) is not int or not 1 <= self.device_id <= 247
                or self.read_mode not in READ_MODES
                or self.transport_mode not in TRANSPORT_MODES
                or self.modbus_backend not in MODBUS_BACKENDS
                or type(self.read_only_fc04) is not bool
                or type(self.detailed_diagnostics) is not bool
                or (self.switch_id is not None and (
                    not isinstance(self.switch_id, str)
                    or not self.switch_id.startswith("switch.") or len(self.switch_id) <= 7))):
            raise ValueError("Invalid Airzone runtime configuration")

    @classmethod
    def from_entry(cls, entry):
        data = entry.data
        if entry.unique_id != data.get("controller_id"):
            raise ValueError("Controller identity not bound to config entry")
        zones = data["zones"]
        if not isinstance(zones, (tuple, list)):
            raise ValueError("Invalid configured zones")
        options = getattr(entry, "options", {})
        return cls(data["controller_id"], data["host"], tuple(zones),
                   data.get("switch_id"), data.get("port", 502), data.get("device_id", 1),
                   options.get("read_mode", data.get("read_mode", READ_BURST)),
                   options.get("transport_mode", data.get("transport_mode", DEFAULT_TRANSPORT)),
                   options.get("detailed_diagnostics", False),
                   normalize_gap_ms(options.get("inter_operation_delay_ms", DEFAULT_GAP_MS)),
                   options.get("modbus_backend", data.get("modbus_backend", DEFAULT_BACKEND)),
                   options.get("read_only_fc04", False))


class AirzoneRuntime:
    def __init__(self, hass, entry_id, config, *, transport=None, switch=None,
                 poll_interval=.25):
        if poll_interval <= 0:
            raise ValueError("Invalid poll scheduler interval")
        if transport is None:
            from .modbus_client import create_transport
            transport = create_transport(config.host, port=config.port,
                                        modbus_backend=config.modbus_backend,
                                        device_id=config.device_id,
                                        gap=config.inter_operation_delay_ms / 1000,
                                        transport_mode=config.transport_mode,
                                        detailed_diagnostics=config.detailed_diagnostics)
        self.hass = hass
        self.entry_id = entry_id
        self.config = config
        self.transport = transport
        self.poll_interval = poll_interval
        self.confirmed = ConfirmedSettings(config.zones)
        self.manager = CommandManager(transport, confirmed_settings=self.confirmed)
        self.manager.suspend(reason="startup")
        self.inventory = JournalInventory(hass, entry_id, controller_id=config.controller_id)
        self.journals = self.inventory.open_journals(switch_id=config.switch_id, zones=config.zones)
        tracker = PresenceTracker(config.zones)
        self.presence = PresenceLifecycle(tracker, create_presence_store(hass, entry_id, tracker))
        self.confirmed_store = ConfirmedStore(hass, entry_id, self.confirmed)
        self.statistics = StatisticsStore(hass, entry_id, self.manager.statistics)
        self.guard = None
        self.power = None
        self.reconciliation = None
        if config.switch_id is not None:
            switch = EntityPowerSwitch(hass, config.switch_id) if switch is None else switch
            if switch.entity_id != config.switch_id:
                raise ValueError("Power switch identity mismatch")
            self.guard = SwitchHealth(configured=True)
            self.power = PowerController(self.manager, switch, self.journals.power,
                presence_lifecycle=self.presence, switch_health=self.guard,
                allow_new_cut=lambda: not self.closed)
            self.reconciliation = SwitchReconciliation(
                self.power, self.journals.power, self._obligations_clear)
        elif switch is not None:
            raise ValueError("Unexpected power switch")
        executor = MaintenanceExecutor(self.manager, self.journals.legacy)
        self.recovery = DurableRecovery(self.manager, self.power, executor, config.zones,
            self.journals.checkpoints, self.journals.power, controller_id=config.controller_id,
            switch_id=config.switch_id)
        self.startup = DurableStartup(self.manager, self.power, self.journals.power,
            self.recovery, self.journals.checkpoints, self.journals.legacy,
            self.journals.incidents, inventory=self.inventory)
        self.automatic = AutomaticRecovery(self.startup)
        self.poller = Poller(self.manager, config.zones, presence_lifecycle=self.presence,
                             read_mode=config.read_mode, switch_health=self.guard,
                             system_bursts=True, read_only_fc04=config.read_only_fc04,
                             # Keep the original I/O budget when the configured
                             # spacing grows; do not extend transport timeout.
                             read_timeout=4 + (config.inter_operation_delay_ms - DEFAULT_GAP_MS) / 1000)
        self.bridge = None
        self.task = None
        self.started = False
        self.closed = False
        self.close_lock = asyncio.Lock()
        self.remove_shutdown_job = None
        self.listeners = set()
        self.last_publication = None
        self.availability_at = None
        self.availability_elapsed = 0.0
        self.availability_seconds = {z: 0.0 for z in config.zones}
        self.availability_previous = {}
        self.control_seconds = {z: 0.0 for z in config.zones}
        self.control_previous = {}
        self.command_pending = {}
        self.command_last = {}
        self.command_revision = 0
        self.command_uncertain = {}
        self.command_latest = {}
        self.maintenance_task = None
        self.abandoned_automatic_task = None
        self.prepared_checkpoint = None
        self.prepared_next_probe = 0.0
        self.blocked_probe_at = 0.0
        self.blocked_presence = None
        self.auto_absence_enabled = False
        self.absence_recovery = AbsenceRecovery()
        self.absence_recovery_blocker = "not_evaluated"
        self.clock_sync = DailyClockSync()
        self.notifications = TransitionNotifications(hass)

    @property
    def control_available(self):
        return (self.started and not self.closed and self.bridge is not None
                and self.bridge.status in TERMINAL and not self.manager.suspended
                and self.poller.maintenance_epoch == self.manager.maintenance_epoch)

    def sample(self, address):
        if not self.control_available:
            return None
        sample = self.poller.samples.get(address)
        if sample is None or sample.value is None:
            return None
        interval = self.poller.health_interval if address == ZONE_PRESENCE else self.poller.fast_interval
        if 21 <= address <= 24:
            interval = self.poller.limits_interval
        if not 0 <= asyncio.get_running_loop().time() - sample.timestamp <= 2 * interval:
            return None
        return sample.value

    def diagnostic_presence(self):
        if self.control_available:
            return self.sample(ZONE_PRESENCE)
        if (self.bridge is not None
                and self.bridge.status in {"temporary_failure", "retry_exhausted", "settings_recovery_required"}
                and asyncio.get_running_loop().time() - self.blocked_probe_at <= 2 * self.poller.health_interval):
            return self.blocked_presence
        return None

    async def _probe_blocked_recovery(self):
        """Read-only presence observation, never evidence for command admission."""
        now = asyncio.get_running_loop().time()
        if (now - self.blocked_probe_at < self.poller.health_interval
                or self.startup.lock.locked()
                or self.automatic.task is not None and not self.automatic.task.done()
                or self.maintenance_task is not None and not self.maintenance_task.done()):
            return
        self.blocked_probe_at = now
        self.blocked_presence = None
        async with self.startup.lock:
            try:
                if (self.closed or self.bridge.status not in
                        {"temporary_failure", "retry_exhausted", "settings_recovery_required"}
                        or self.automatic.task is not None and not self.automatic.task.done()
                        or self.maintenance_task is not None and not self.maintenance_task.done()
                        or self.power is None or not binding_valid(self.config)
                        or self.manager.maintenance_owner is not None
                        or self.manager.suspension_reasons - {"startup", "maintenance", "health"}
                        or "startup" not in self.manager.suspension_reasons
                        or self.power.lock.locked()
                        or await self.power.switch.state() != "on"):
                    return
                await self.inventory.validate()
                marker = await self.journals.power.raw_marker()
                incidents = await self.journals.incidents.snapshot()
                if (await self.inventory.global_recovery_active()
                        or marker is None or marker["pending"] or marker.get("incoherent", False)
                        or marker["switch_id"] != self.config.switch_id
                        or await self.journals.legacy.load() is not None
                        or incidents["active"] is not None or incidents.get("deferred")
                        or incidents.get("history_loss_review")):
                    return
                checkpoint = await self.journals.checkpoints.load()
                if (checkpoint is None or checkpoint.stage in ("prepared", "power_started")
                        or checkpoint.controller_id != self.config.controller_id
                        or checkpoint.switch_id != self.config.switch_id):
                    return
                # Keep startup protection and the repair approval epoch intact.
                # The startup lock serializes this read-only path with recovery.
                if await self.power.switch.state() != "on":
                    return
                await self.manager.execute(SYSTEM_MODE, blocked_probe=True,
                    timeout=self.poller.read_timeout, max_attempts=1)
                result = await self.manager.execute(ZONE_PRESENCE, blocked_probe=True,
                    timeout=self.poller.read_timeout, max_attempts=1)
                if (result.status == "confirmed"
                        and await self.power.switch.state() == "on"
                        and await self.journals.power.raw_marker() == marker):
                    self.blocked_presence = result.value
            except Exception:
                _LOGGER.debug("Blocked recovery diagnostic unavailable", exc_info=True)

    def display_sample(self, address):
        """Bounded last confirmed value for UI only; never refresh its timestamp."""
        if not self.control_available:
            return None
        sample = self.poller.last_good.get(address)
        if sample is None:
            return None
        interval = self.poller.health_interval if address == ZONE_PRESENCE else self.poller.fast_interval
        if 21 <= address <= 24:
            interval = self.poller.limits_interval
        if not 0 <= asyncio.get_running_loop().time() - sample.timestamp <= 2 * interval:
            return None
        if address != ZONE_PRESENCE and self.display_sample(ZONE_PRESENCE) is None:
            return None
        return sample.value

    def zone_display_available(self, zone):
        presence = self.display_sample(ZONE_PRESENCE)
        if zone not in self.config.zones or presence is None or not presence & presence_mask((zone,)):
            return False
        return all(self.display_sample(zone_address(zone, offset)) is not None for offset in
                   (ZONE_STATE, ZONE_TARGET, ZONE_CURRENT, ZONE_MIN, ZONE_MAX))

    def zone_available(self, zone):
        presence = self.sample(ZONE_PRESENCE)
        if zone not in self.config.zones or presence is None or not presence & presence_mask((zone,)):
            return False
        return all(self.sample(zone_address(zone, offset)) is not None for offset in
                   (ZONE_STATE, ZONE_TARGET, ZONE_CURRENT, ZONE_MIN, ZONE_MAX))

    def subscribe(self, callback):
        self.listeners.add(callback)
        return lambda: self.listeners.discard(callback)

    def publish_state(self):
        # Deduplicate scheduler ticks and include freshness/suspension changes.
        self.notifications.observe(self)
        now = asyncio.get_running_loop().time()
        displayed = {z: self.zone_display_available(z) for z in self.config.zones}
        if self.availability_at is not None:
            elapsed = max(0, now - self.availability_at)
            self.availability_elapsed += elapsed
            for zone, was_available in self.availability_previous.items():
                if was_available:
                    self.availability_seconds[zone] += elapsed
            for zone, was_ready in self.control_previous.items():
                if was_ready:
                    self.control_seconds[zone] += elapsed
        self.availability_at = now
        self.availability_previous = displayed
        self.control_previous = {z: self.zone_available(z) for z in self.config.zones}
        signature = (self.control_available, self.maintenance_available,
            self.abandon_restoration_available,
            tuple(sorted(displayed.items())),
            tuple(sorted((address, self.display_sample(address)) for address in self.poller.last_good)),
            tuple(sorted(
            (address, self.sample(address)) for address in self.poller.samples)),
            self.bridge.status if self.bridge else self.automatic.status,
            self.automatic.retries, self.poller.health.state, self.diagnostic_presence(),
            self.manager.statistics.revision, self.command_revision,
            tuple((z, self.command_attributes(z)["command_uncertain"]) for z in (*self.config.zones, None)),
            tuple((z, r.state, r.loss_count) for z, r in self.presence.tracker.records.items()),
            None if self.guard is None else (self.guard.state,
                self.guard.electrically_qualified(),
                self.guard.can_restart(self.power.clock())))
        if signature != self.last_publication:
            self.last_publication = signature
            for callback in tuple(self.listeners):
                callback()

    def command_attributes(self, zone):
        pending = [data for key, data in self.command_pending.items() if key[0] == zone]
        last = self.command_last.get(zone, {})
        uncertain = any(key[0] == zone and (self.poller.last_good.get(key[1]) is None or
            self.poller.last_good[key[1]].timestamp <= timestamp)
            for key, timestamp in self.command_uncertain.items())
        return {"command_pending": bool(pending),
                "command_uncertain": uncertain,
                "command_requested": [data[1] for data in pending],
                "last_command_status": last.get("status"),
                "last_command_duration": last.get("duration"),
                "last_command_attempts": last.get("attempts")}

    async def command(self, address, *, value, mask=0xffff, zone=None):
        """Use only the shared verified command manager for entity writes."""
        loop = asyncio.get_running_loop()
        started = loop.time()
        key = (zone, address, mask)
        token = object()
        status = "refused"
        attempts = 0
        if not self.control_available or (zone is not None and not self.zone_available(zone)):
            self.manager.statistics.command("entity_write", status, attempts, loop.time() - started)
            self.command_last[zone] = {"status": status, "duration": 0.0, "attempts": attempts}
            self.command_revision += 1
            self.publish_state()
            raise HomeAssistantError("Airzone control unavailable")
        self.command_latest[zone] = token
        self.command_pending[key] = (token, {"address": address, "value": value, "mask": mask})
        self.command_revision += 1
        generation = self.manager.generation
        status = "error"
        try:
            self.publish_state()
            result = await self.manager.execute(address, value=value, mask=mask,
                presence_mask=0 if zone is None else presence_mask((zone,)),
                timeout=120)
            status, attempts = result.status, result.attempts
            if (status != "confirmed" or not self.control_available
                    or generation != self.manager.generation):
                if status == "confirmed":
                    status = "suspended"
                if status not in ("superseded", "suspended"):
                    self.poller.due[address if self.poller.read_mode != READ_BURST else
                        SYSTEM_MODE if zone is None else zone_address(zone, ZONE_STATE)] = 0
                raise HomeAssistantError(f"Airzone command not confirmed: {status}")
            self.poller._record(address, result.value, loop.time())
            self.command_uncertain.pop(key, None)
            return result.value
        except asyncio.CancelledError:
            status = "cancelled"
            raise
        finally:
            self.manager.statistics.command("entity_write", status, attempts, loop.time() - started)
            if self.command_pending.get(key, (None,))[0] is token:
                del self.command_pending[key]
                if status in ("expired", "error", "cancelled", "suspended"):
                    self.command_uncertain[key] = loop.time()
            if self.command_latest.get(zone) is token:
                self.command_last[zone] = {"status": status,
                    "duration": round(loop.time() - started, 3), "attempts": attempts}
            self.command_revision += 1
            self.publish_state()

    def _manual_absence_snapshot(self):
        """Read-only admission for explicit recovery during health suspension.

        This does not depend on opt-in automatic arming or its candidate.
        A recent confirmed zero, two consecutive valid zero reads and the
        existing electrical qualification are still required. Never use
        unknown communication as absence evidence.
        """
        health = self.poller.health
        now = asyncio.get_running_loop().time()
        sample = self.poller.samples.get(ZONE_PRESENCE)
        if (self.power is None or self.guard is None
                or self.manager.suspension_reasons != {"health"}
                or not health.tripped or health.state != "zones_lost"
                or sample is None or sample.value is None
                or sample.value & self.poller.mask
                or sample.timestamp != health.last_sample
                or not 0 <= now - sample.timestamp <= health.max_sample_gap
                or self.absence_recovery.epoch != self.manager.maintenance_epoch
                or self.absence_recovery.zero_reads < 2
                or not self.guard.can_restart(self.power.clock())):
            return None
        try:
            mode, settings = self.confirmed.snapshot(max_age=MANUAL_ABSENCE_SETTINGS_MAX_AGE)
            if mode not in (1, 3, 4):
                return None
            return mode, settings
        except (ValueError, KeyError):
            return None

    async def _eligible_prepared_checkpoint(self):
        """Read only: exactly one matching, unstarted durable obligation."""
        if (self.closed or self.power is None or self.guard is None
                or not binding_valid(self.config)
                or "startup" not in self.manager.suspension_reasons
                or self.manager.suspension_reasons - {"startup", "maintenance", "health"}
                or self.manager.maintenance_owner is not None
                or self.power.lock.locked()
                or self.automatic.task is not None and not self.automatic.task.done()):
            return None
        await self.inventory.validate()
        if await self.inventory.global_recovery_active():
            return None
        marker = await self.journals.power.raw_marker()
        incidents = await self.journals.incidents.snapshot()
        if (marker is None or marker["pending"] or marker.get("incoherent", False)
                or marker["switch_id"] != self.config.switch_id
                or incidents["active"] is not None or incidents.get("deferred")
                or incidents.get("history_loss_review")
                or await self.journals.legacy.load() is not None):
            return None
        checkpoint = await self.journals.checkpoints.load()
        if (checkpoint is None or checkpoint.stage != "prepared"
                or checkpoint.controller_id != self.config.controller_id
                or checkpoint.switch_id != self.config.switch_id
                or tuple(z.zone for z in checkpoint.settings) != self.config.zones):
            return None
        return checkpoint

    async def _probe_prepared_recovery(self):
        """Passive, owned FC03 checks while all ordinary control stays blocked."""
        if self.power is None or self.guard is None:
            return
        now = self.power.clock()
        if now < self.prepared_next_probe or self.startup.lock.locked():
            return
        self.prepared_checkpoint = None
        self.prepared_next_probe = now + self.poller.health_interval
        async with self.startup.lock:
            if self.bridge.status != "interrupted_preparation":
                return
            try:
                checkpoint = await self._eligible_prepared_checkpoint()
                self.guard.observe_switch(self.power.clock(), await self.power.switch.state())
                if checkpoint is None or self.guard.state != "on":
                    self.guard.invalidate(self.power.clock())
                    return
                # Establish exclusive ownership before temporarily removing
                # startup suspension. Reinstall startup before releasing it.
                had_maintenance = "maintenance" in self.manager.suspension_reasons
                owner = self.manager.begin_maintenance()
                self.manager.resume(reason="startup")
                try:
                    await self.manager.drain()
                    mode = await self.manager.execute(SYSTEM_MODE, owner=owner,
                        timeout=self.poller.read_timeout, max_attempts=1)
                    presence = await self.manager.execute(ZONE_PRESENCE, owner=owner,
                        timeout=self.poller.read_timeout, max_attempts=1)
                finally:
                    self.manager.suspend(reason="startup")
                    self.manager.end_maintenance(owner, resolved=not had_maintenance)
                self.guard.observe_switch(self.power.clock(), await self.power.switch.state())
                valid = (mode.status == "confirmed" and mode.value is not None
                         and mode.value & MODE_MASK == checkpoint.mode
                         and presence.status == "confirmed" and presence.value is not None
                         and not presence.value & self.poller.mask)
                self.guard.observe_probe(self.power.clock(), confirmed=valid)
                self.guard.tick(self.power.clock(), obligations_clear=valid)
                if valid and self.guard.can_restart(self.power.clock()):
                    self.prepared_checkpoint = checkpoint
            except Exception:
                self.guard.invalidate(self.power.clock())
                _LOGGER.debug("Prepared recovery qualification unavailable", exc_info=True)

    def _prepared_button_ready(self):
        return (self.bridge.status == "interrupted_preparation"
                and self.prepared_checkpoint is not None
                and self.guard is not None
                and self.guard.can_restart(self.power.clock())
                and "startup" in self.manager.suspension_reasons
                and not self.manager.suspension_reasons - {"startup", "maintenance", "health"}
                and not self.power.lock.locked())

    @property
    def maintenance_available(self):
        if (not self.started or self.closed or not binding_valid(self.config)
                or self.bridge is None
                or self.maintenance_task is not None and not self.maintenance_task.done()
                or self.manager.maintenance_owner is not None):
            return False
        if self.bridge.status == "interrupted_preparation":
            return self._prepared_button_ready()
        if self.bridge.status != "normal":
            return False
        if not self.control_available:
            return self._manual_absence_snapshot() is not None
        mode = self.sample(SYSTEM_MODE)
        if mode is None or mode & MODE_MASK not in (1, 3, 4):
            return False
        if not all(self.zone_available(z) for z in self.config.zones):
            return False
        return self.guard is None or self.guard.can_restart(self.power.clock())

    @property
    def abandon_restoration_available(self):
        if (not self.started or self.closed or self.bridge is None
                or self.bridge.status not in {"waiting_retry", "retry_exhausted",
                    "temporary_failure", "settings_recovery_required"}
                or "startup" not in self.manager.suspension_reasons
                or self.manager.suspension_reasons - {"startup", "maintenance", "health"}
                or self.manager.maintenance_owner is not None
                or (self.maintenance_task is not None and not self.maintenance_task.done())
                or (self.power is not None and self.power.lock.locked())):
            return False
        task = self.automatic.task
        return task is None or task.done() or self.automatic.waiting

    async def async_abandon_restoration(self):
        """Operator escape from settings replay, never from electrical obligations."""
        if not self.abandon_restoration_available:
            raise HomeAssistantError("No inactive restoration to abandon")
        # Same lock order as RepairsBridge.apply; stale dialogs cannot replay.
        async with self.bridge.lock:
            async with self.startup.lock:
                if not self.abandon_restoration_available or not binding_valid(self.config):
                    raise HomeAssistantError("Restoration or controller changed")
                await self.inventory.validate()
                marker = await self.journals.power.raw_marker()
                incidents = await self.journals.incidents.snapshot()
                checkpoint = await self.journals.checkpoints.load()
                if (marker is None or marker["pending"]
                        or marker["switch_id"] != self.config.switch_id
                        or (marker.get("incoherent") and self.guard is None)
                        or incidents["active"] is not None or incidents.get("deferred")
                        or incidents.get("history_loss_review")
                        or await self.journals.legacy.load() is not None
                        or checkpoint is None
                        or checkpoint.stage in ("prepared", "power_started")):
                    raise HomeAssistantError("Independent electrical or journal obligation remains")
                # Supersede the retry timer before any disk operation. Do not
                # cancel an active transfer: the startup lock excludes it.
                task = self.automatic.task
                self.startup.attempt_id += 1
                self.startup.retryable = False
                if task is not None and not task.done():
                    if not self.automatic.waiting:
                        raise HomeAssistantError("Recovery attempt already active")
                    self.abandoned_automatic_task = task
                    task.cancel()
                    try:
                        await task
                    except asyncio.CancelledError:
                        pass
                try:
                    await self.manager.drain()
                    # Never use pre-abandonment targets for a future automatic cut.
                    self.confirmed.values.clear()
                    self.confirmed.revision += 1
                    await self.confirmed_store.flush()
                    await self.journals.checkpoints.abandon(expected=checkpoint)
                except Exception:
                    self.bridge.publish("settings_recovery_required", rotate=True)
                    raise
                self.prepared_checkpoint = None
                self.blocked_presence = None
                self.manager.maintenance_epoch += 1
                if self.guard is not None:
                    self.guard.invalidate(self.power.clock())
                    if marker.get("incoherent"):
                        self.guard.hold_incoherence(self.power.clock())
                self.manager.resume(reason="maintenance")
                self.manager.resume(reason="startup")
                # Health suspension is deliberately retained until fresh polling.
                self.bridge.publish("degraded" if marker.get("incoherent") else "normal")
                self.notifications.restoration_abandoned()
        self.publish_state()

    async def async_request_maintenance(self):
        """Explicit request only. Return after admission, not after restoration."""
        if not self.maintenance_available or self.startup.lock.locked():
            raise HomeAssistantError("Airzone maintenance not currently authorized")
        async with self.startup.lock:
            if self.bridge.status == "interrupted_preparation":
                checkpoint = await self._eligible_prepared_checkpoint()
                if (checkpoint is None or checkpoint != self.prepared_checkpoint
                        or not self.maintenance_available or self.manager.pending):
                    raise HomeAssistantError("Prepared recovery authorization changed")
                self.prepared_checkpoint = None
                self.bridge.publish("recovering")
                self.maintenance_task = asyncio.create_task(
                    self._perform_prepared_maintenance(checkpoint))
                self.publish_state()
                return
            absent = self.manager.suspension_reasons == {"health"}
            if not await self._obligations_clear(allow_health=absent):
                raise HomeAssistantError("Unresolved Airzone recovery obligation")
            if not self.maintenance_available or self.manager.pending:
                raise HomeAssistantError("Airzone state changed or command still active")
            try:
                if absent:
                    snapshot = self._manual_absence_snapshot()
                    if snapshot is None:
                        raise ValueError("Confirmed absence or saved settings changed")
                    mode, settings = snapshot
                else:
                    mode, settings = self.confirmed.snapshot(max_age=2 * self.poller.fast_interval)
                    if mode != self.sample(SYSTEM_MODE) & MODE_MASK:
                        raise ValueError("Operating mode changed")
            except (ValueError, KeyError, TypeError) as err:
                raise HomeAssistantError("Fresh confirmed settings required") from err
            # Close admission before yielding. The durable coordinator owns
            # the exclusive maintenance boundary and writes the checkpoint
            # before any electrical action. Never accept a second request.
            self.bridge.publish("recovering")
            self.maintenance_task = asyncio.create_task(
                self._perform_maintenance(mode, settings, require_all_absent=absent,
                                          explicit_absence=absent))
        self.publish_state()

    async def _perform_prepared_maintenance(self, checkpoint):
        """Explicit button only; reuse the checkpoint, never clear it on load."""
        try:
            async with self.startup.lock:
                if (await self._eligible_prepared_checkpoint() != checkpoint
                        or not self.guard.can_restart(self.power.clock())):
                    raise HomeAssistantError("Prepared recovery evidence changed")
                if await self.power.switch.state() != "on":
                    raise HomeAssistantError("Power switch not on")
                # Maintenance suspension blocks ordinary commands without
                # creating a health suspension not owned by HealthGuard.
                self.manager.suspend(reason="maintenance")
                self.manager.resume(reason="startup")
                failures = await self.recovery.retry_prepared(
                    checkpoint=checkpoint, confirmed=True)
                if failures:
                    raise HomeAssistantError("Airzone restoration incomplete")
                self.manager.resume(reason="health")
                marker = await self.journals.power.raw_marker()
                self.bridge.publish("degraded" if marker and marker.get("incoherent")
                                    else "normal")
        except Exception:
            _LOGGER.warning("Explicit prepared recovery did not complete", exc_info=True)
            async with self.startup.lock:
                self.manager.suspend(reason="startup")
                self.prepared_checkpoint = None
                self.prepared_next_probe = 0
                if not self.closed:
                    self.automatic.start()
        finally:
            if not self.closed:
                self.publish_state()

    async def _consider_absence_recovery(self):
        def blocked(reason):
            self.absence_recovery_blocker = reason

        if not self.auto_absence_enabled:
            return blocked("disabled")
        if self.power is None or not binding_valid(self.config):
            return blocked("power_binding_invalid")
        if self.closed or self.bridge.status != "normal":
            return blocked("runtime_not_normal")
        health = self.poller.health
        if health.state != "zones_lost":
            return blocked("absence_not_confirmed")
        if not health.tripped:
            return blocked("health_delay")
        if self.manager.suspension_reasons != {"health"}:
            return blocked("other_suspension")
        if (self.startup.lock.locked() or self.manager.pending
                or self.maintenance_task is not None and not self.maintenance_task.done()):
            return blocked("operation_in_progress")
        now = asyncio.get_running_loop().time()
        candidate = self.absence_recovery.eligible(now,
            epoch=self.manager.maintenance_epoch, delay=health.loss_after,
            max_gap=health.max_sample_gap)
        if candidate is None:
            return blocked("absence_evidence_incomplete")
        async with self.startup.lock:
            if not await self._obligations_clear(allow_health=True):
                return blocked("durable_obligation")
            if self.closed or self.manager.suspension_reasons != {"health"} or self.manager.pending:
                return blocked("authorization_changed")
            if not self.guard.can_restart(self.power.clock()):
                return blocked("power_not_qualified")
            if self.absence_recovery.eligible(asyncio.get_running_loop().time(),
                    epoch=self.manager.maintenance_epoch, delay=health.loss_after,
                    max_gap=health.max_sample_gap) != candidate:
                return blocked("absence_evidence_changed")
            self.absence_recovery.consume(candidate)
            self.absence_recovery_blocker = "admitted"
            self.bridge.publish("recovering")
            self.maintenance_task = asyncio.create_task(self._perform_maintenance(
                candidate.mode, candidate.settings, require_all_absent=True))

    async def _perform_maintenance(self, mode, settings, *, require_all_absent=False,
                                   explicit_absence=False):
        try:
            async with self.startup.lock:
                if self.closed:
                    return
                if not await self._obligations_clear(allow_health=require_all_absent):
                    raise HomeAssistantError("Recovery evidence changed before maintenance")
                if require_all_absent and (
                        self.manager.suspension_reasons != {"health"}
                        or self.poller.health.state != "zones_lost"
                        or not self.guard.can_restart(self.power.clock())):
                    raise HomeAssistantError("Absence authorization changed")
                if explicit_absence and self._manual_absence_snapshot() != (mode, settings):
                    raise HomeAssistantError("Explicit absence evidence changed")
                if self.power is None:
                    await self.recovery.prepare_manual(settings, approved_mode=mode)
                    await self.presence.before_power()
                    self.manager.suspend(reason="startup")
                    self.bridge.publish("await_manual_confirmation", rotate=True)
                    return
                failures = await self.recovery.run(settings, approved_mode=mode,
                    require_all_absent=require_all_absent)
                if failures:
                    raise HomeAssistantError("Airzone restoration incomplete")
                marker = await self.journals.power.raw_marker()
                self.bridge.publish("degraded" if marker and marker.get("incoherent")
                                    else "normal")
        except Exception:
            # Only resume existing durable obligations; never repeat a new
            # OFF. A known clean pre-dispatch cancellation can return to
            # normal immediately, with fresh samples required by the epoch.
            _LOGGER.warning("Airzone maintenance did not complete", exc_info=True)
            async with self.startup.lock:
                if await self._obligations_clear(allow_health=require_all_absent):
                    marker = await self.journals.power.raw_marker()
                    self.bridge.publish("degraded" if marker and marker.get("incoherent")
                                        else "normal")
                else:
                    self.manager.suspend(reason="startup")
                    if not self.closed:
                        self.automatic.start()
        finally:
            if not self.closed:
                self.publish_state()

    def local_now(self):
        return datetime.now(ZoneInfo(self.hass.config.time_zone))

    async def _maybe_sync_clock(self):
        if (not self.control_available or not binding_valid(self.config)
                or self.manager.pending or self.sample(SYSTEM_MODE) is None):
            return
        now = self.local_now()
        if not self.clock_sync.due(now):
            return
        result = await self.manager.synchronize_clock(self.local_now)
        self.clock_sync.record(now, confirmed=result.status == "confirmed")
        if result.status == "confirmed" and self.control_available:
            self.poller._record(SYSTEM_CLOCK, result.value, asyncio.get_running_loop().time())

    async def async_prepare_communication_change(self):
        """Close admission and drain the existing client before an options reload.

        A protocol handoff may wait for an operator to change the gateway.
        Abandoning that form leaves this runtime paused; reload only after
        restoring the gateway's original protocol.
        """
        if self.closed or self.bridge is None or self.bridge.status not in TERMINAL:
            raise HomeAssistantError("Communication reconfiguration unavailable")
        # A routine poll or electrical qualification can hold these locks.
        # Wait for the poll to finish instead of rejecting an otherwise safe
        # options change. Do not cancel a transaction or bypass durable checks.
        async with AsyncExitStack() as locks:
            try:
                async with asyncio.timeout(self.poller.read_timeout + 2):
                    await locks.enter_async_context(self.startup.lock)
                    await locks.enter_async_context(self.poller.lock)
            except TimeoutError as err:
                raise HomeAssistantError("Controller busy; retry configuration") from err
            if (self.closed or self.bridge.status not in TERMINAL
                    or self.maintenance_task is not None and not self.maintenance_task.done()):
                raise HomeAssistantError("Communication reconfiguration unavailable")
            if not await self._obligations_clear(allow_health=True):
                raise HomeAssistantError("Unresolved recovery obligation")
            marker = await self.journals.power.raw_marker()
            if (marker is None or marker.get("incoherent", False)
                    or self.closed or self.bridge.status not in TERMINAL
                    or self.manager.suspension_reasons - {"health"}
                    or self.manager.pending
                    or self.maintenance_task is not None and not self.maintenance_task.done()):
                raise HomeAssistantError("Controller or recovery state not stable")
            self.manager.suspend(reason="startup")
            await self.manager.drain()
            await async_close_transport(self.transport)
        self.publish_state()

    async def async_prepare_switch_reconfigure(self, switch_id):
        """Freeze old runtime before config-entry update; no journal mutation."""
        from .power_identity import valid_switch_id
        if (not valid_switch_id(switch_id) or switch_id == self.config.switch_id
                or not binding_valid(self.config) or not self.control_available
                or self.bridge.status != "normal" or self.startup.lock.locked()):
            raise HomeAssistantError("Switch reconfiguration unavailable")
        async with self.startup.lock:
            if not await self._obligations_clear():
                raise HomeAssistantError("Unresolved recovery obligation")
            marker = await self.journals.power.raw_marker()
            if (marker is None or marker.get("incoherent", False)
                    or not self.control_available or self.manager.pending
                    or self.maintenance_task is not None and not self.maintenance_task.done()
                    or not all(self.zone_available(z) for z in self.config.zones)):
                raise HomeAssistantError("Controller or recovery state not stable")
            if switch_id is not None:
                state = self.hass.states.get(switch_id)
                if state is None or state.state != "on":
                    raise HomeAssistantError("Replacement switch must already be ON")
            # No await between the final check and closing old admission.
            self.manager.suspend(reason="startup")
            self.bridge.publish("recovering")
        self.publish_state()

    async def verify_controller(self, owner):
        # No serial number is available in the supported legacy map.
        # This checks the immutable installation binding and exclusive owner;
        # the caller must independently verify physical mode/presence.
        return (not self.closed and owner is not None
                and owner is self.manager.repair_owner
                and binding_valid(self.config))

    async def verify_settings_power(self):
        if not await self.verify_controller(self.manager.repair_owner):
            return False
        return self.power is None or await self.power.switch.state() == "on"

    async def _obligations_clear(self, *, allow_health=False):
        if (self.manager.suspension_reasons - ({"health"} if allow_health else set())
                or self.manager.maintenance_owner is not None):
            return False
        try:
            await self.inventory.validate()
            marker = await self.journals.power.raw_marker()
            incidents = await self.journals.incidents.snapshot()
            return (marker is not None and not marker["pending"]
                    and marker["switch_id"] == self.config.switch_id
                    and incidents["active"] is None and not incidents.get("deferred")
                    and not incidents.get("history_loss_review")
                    and await self.journals.checkpoints.load() is None
                    and await self.journals.legacy.load() is None)
        except Exception:
            return False

    async def start(self):
        if self.started or self.closed:
            raise RuntimeError("Runtime already started or closed")
        self.started = True
        try:
            await self.presence.start()
            await self.confirmed_store.load()
            await self.statistics.start()
            # The operator-confirmed fixed endpoint is the installation
            # identity. Repair engines separately verify live mode/presence.
            bound = binding_valid(self.config)
            self.bridge = RepairsBridge(self.hass, self.entry_id, self.startup,
                automatic=self.automatic,
                verify_power_controller=self.verify_controller if bound else None,
                verify_settings_power=self.verify_settings_power if bound else None)
            self.notifications.start()
            self.automatic.start()
            self.task = asyncio.create_task(self._run())
            # Drain before HA stops accepting durable journal writes.
            self.remove_shutdown_job = self.hass.async_add_shutdown_job(
                HassJob(self.close, name="Airzone runtime shutdown"))
        except BaseException:
            await self.close()
            raise

    async def _observe_automatic(self, task):
        """Publish progress without cancelling the durable recovery task."""
        while not task.done() and not self.closed:
            status = "waiting_retry" if self.automatic.waiting else "recovering"
            if self.bridge.status != status:
                self.bridge.publish(status)
            self.publish_state()
            await asyncio.wait({task}, timeout=self.poll_interval)
        if not self.closed:
            if task is self.abandoned_automatic_task:
                return
            result = await asyncio.shield(task)
            if task is self.abandoned_automatic_task:
                return
            self.bridge.publish(await self.bridge._route(result))
            self.publish_state()

    async def _run(self):
        try:
            observed = self.automatic.task
            await self._observe_automatic(observed)
            while not self.closed:
                # A failed fresh maintenance may start bounded continuation.
                # This is the existing startup engine, not another new cut.
                if observed is not self.automatic.task:
                    observed = self.automatic.task
                    await self._observe_automatic(observed)
                if self.bridge.status in TERMINAL and "startup" not in self.manager.suspension_reasons:
                    await self.step()
                elif self.bridge.status == "interrupted_preparation":
                    await self._probe_prepared_recovery()
                elif self.bridge.status in {"temporary_failure", "retry_exhausted", "settings_recovery_required"}:
                    await self._probe_blocked_recovery()
                self.publish_state()
                await asyncio.sleep(self.poll_interval)
        except asyncio.CancelledError:
            raise
        except Exception:
            self.manager.suspend(reason="startup")
            if not self.closed and self.bridge is not None:
                self.bridge.publish("intervention_required")
                self.publish_state()
            _LOGGER.exception("Airzone runtime stopped after an unexpected failure")

    async def step(self):
        """One scheduler step; no extra Modbus probes for switch supervision."""
        if self.closed or not self.started:
            raise RuntimeError("Runtime not active")
        if self.bridge is None or self.bridge.status not in TERMINAL:
            return
        if "startup" in self.manager.suspension_reasons:
            return
        previous_probe = self.poller.next_health
        if self.guard is not None:
            self.guard.observe_switch(self.power.clock(), await self.power.switch.state())
        await self.poller.step()
        if self.poller.next_health != previous_probe:
            sample = self.poller.samples.get(ZONE_PRESENCE)
            health = self.poller.health
            word = (sample.value if sample is not None and
                    sample.timestamp == health.last_sample else None)
            self.absence_recovery.observe(asyncio.get_running_loop().time(), word,
                mask=self.poller.mask, epoch=self.manager.maintenance_epoch,
                max_gap=health.max_sample_gap,
                snapshot=lambda: self.confirmed.snapshot(max_age=2 * self.poller.fast_interval))
        if self.guard is not None and self.poller.next_health != previous_probe:
            try:
                async with self.startup.lock:
                    if self.manager.maintenance_owner is None:
                        if not self.guard.persisted_incoherence:
                            self.guard.tick(self.power.clock(),
                                            obligations_clear=await self._obligations_clear(
                                                allow_health=self.poller.health.state == "zones_lost"))
                        if await self.reconciliation.step():
                            self.bridge.publish("normal")
            except Exception:
                self.guard.invalidate(self.power.clock())
                _LOGGER.warning("Airzone electrical qualification unavailable", exc_info=True)
        if self.poller.next_health != previous_probe:
            await self.confirmed_store.flush()
            await self._consider_absence_recovery()
        await self._maybe_sync_clock()

    async def close(self):
        """Stop producers, drain recovery/repair, flush and close transport."""
        async with self.close_lock:
            if self.closed:
                return
            self.closed = True
            if self.remove_shutdown_job is not None:
                self.remove_shutdown_job()
                self.remove_shutdown_job = None
            self.publish_state()
            try:
                if self.task is not None:
                    self.task.cancel()
                    try:
                        await self.task
                    except asyncio.CancelledError:
                        pass
                # Never cancel a dispatched electrical operation on unload.
                if self.maintenance_task is not None:
                    await asyncio.shield(self.maintenance_task)
                if self.bridge is not None:
                    await self.bridge.close()
                await self.automatic.close()
                self.manager.suspend(reason="startup")
                await self.manager.drain()
            finally:
                try:
                    await self.notifications.close()
                    await self.presence.close()
                    await self.confirmed_store.flush()
                    await self.statistics.close()
                finally:
                    try:
                        await async_close_transport(self.transport)
                    finally:
                        self.listeners.clear()

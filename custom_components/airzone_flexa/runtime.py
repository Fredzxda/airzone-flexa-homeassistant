"""Single config-entry owner of transport, persistence and recovery lifecycle."""
import asyncio
import logging
from dataclasses import dataclass

from .automatic_recovery import AutomaticRecovery
from .command_manager import CommandManager
from .confirmed_settings import ConfirmedSettings
from .confirmed_store import ConfirmedStore
from .durable_recovery import DurableRecovery
from .durable_startup import DurableStartup
from .journal_inventory import JournalInventory
from .installation import binding_valid
from .maintenance import MaintenanceExecutor
from .poller import Poller
from .power import PowerController
from .power_switch import EntityPowerSwitch
from .presence import PresenceTracker
from .presence_lifecycle import PresenceLifecycle
from .presence_store import create_presence_store
from .read_mode import READ_BURST
from .repairs import RepairsBridge, TERMINAL
from .statistics_store import StatisticsStore
from .switch_health import SwitchHealth
from .switch_reconciliation import SwitchReconciliation

_LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True)
class RuntimeConfig:
    controller_id: str
    host: str
    zones: tuple[int, ...]
    switch_id: str | None = None
    port: int = 502
    device_id: int = 1

    def __post_init__(self):
        if (not isinstance(self.controller_id, str) or not self.controller_id.strip()
                or not isinstance(self.host, str) or not self.host.strip()
                or not isinstance(self.zones, tuple) or not self.zones
                or any(type(z) is not int or not 1 <= z <= 6 for z in self.zones)
                or self.zones != tuple(sorted(set(self.zones)))
                or type(self.port) is not int or not 1 <= self.port <= 65535
                or type(self.device_id) is not int or not 1 <= self.device_id <= 247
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
        if data.get("read_mode", READ_BURST) != READ_BURST:
            raise ValueError("Ordinary runtime requires burst reads")
        return cls(data["controller_id"], data["host"], tuple(zones),
                   data.get("switch_id"), data.get("port", 502), data.get("device_id", 1))


class AirzoneRuntime:
    def __init__(self, hass, entry_id, config, *, transport=None, switch=None,
                 poll_interval=.25):
        if poll_interval <= 0:
            raise ValueError("Invalid poll scheduler interval")
        if transport is None:
            from .modbus_client import ModbusTransport
            transport = ModbusTransport(config.host, port=config.port,
                                        device_id=config.device_id, gap=.2)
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
                presence_lifecycle=self.presence, switch_health=self.guard)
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
                             read_mode=READ_BURST, switch_health=self.guard)
        self.bridge = None
        self.task = None
        self.started = False
        self.closed = False
        self.close_lock = asyncio.Lock()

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

    async def _obligations_clear(self):
        if self.manager.suspended or self.manager.maintenance_owner is not None:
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
            self.automatic.start()
            self.task = asyncio.create_task(self._run())
        except BaseException:
            await self.close()
            raise

    async def _run(self):
        try:
            result = await asyncio.shield(self.automatic.task)
            if self.closed:
                return
            self.bridge.publish(await self.bridge._route(result))
            while not self.closed:
                if self.bridge.status in TERMINAL and "startup" not in self.manager.suspension_reasons:
                    await self.step()
                await asyncio.sleep(self.poll_interval)
        except asyncio.CancelledError:
            raise
        except Exception:
            self.manager.suspend(reason="startup")
            if not self.closed and self.bridge is not None:
                self.bridge.publish("intervention_required")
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
        if self.guard is not None and self.poller.next_health != previous_probe:
            try:
                async with self.startup.lock:
                    if self.manager.maintenance_owner is None:
                        if not self.guard.persisted_incoherence:
                            self.guard.tick(self.power.clock(),
                                            obligations_clear=await self._obligations_clear())
                        if await self.reconciliation.step():
                            self.bridge.publish("normal")
            except Exception:
                self.guard.invalidate(self.power.clock())
                _LOGGER.warning("Airzone electrical qualification unavailable", exc_info=True)
        if self.poller.next_health != previous_probe:
            await self.confirmed_store.flush()

    async def close(self):
        """Stop producers, drain recovery/repair, flush and close transport."""
        async with self.close_lock:
            if self.closed:
                return
            self.closed = True
            try:
                if self.task is not None:
                    self.task.cancel()
                    try:
                        await self.task
                    except asyncio.CancelledError:
                        pass
                if self.bridge is not None:
                    await self.bridge.close()
                await self.automatic.close()
                self.manager.suspend(reason="startup")
                await self.manager.drain()
            finally:
                try:
                    await self.presence.close()
                    await self.confirmed_store.flush()
                    await self.statistics.close()
                finally:
                    self.transport.close()

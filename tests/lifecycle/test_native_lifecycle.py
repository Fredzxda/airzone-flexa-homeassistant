"""Native HA loader, config-entry manager, real platforms, services and TCP.

Only the loopback installation identity restriction is bypassed. No mocked
config-entry forwarding, entity platform, service registry, transport or disk.
"""
import asyncio
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from homeassistant import loader
from homeassistant.bootstrap import async_load_base_functionality
from homeassistant.config_entries import ConfigEntries, ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.setup import async_setup_component

from custom_components.airzone_flexa.repairs import async_create_fix_flow
from tests.fixtures.flexa_tcp import FlexaTCP


DOMAIN = "airzone_flexa"


class NativeLifecycleTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.hass = HomeAssistant(directory.name)
        self.addAsyncCleanup(self.hass.async_stop, force=True)
        self.server = await FlexaTCP().start()
        self.addAsyncCleanup(self.server.close)
        loader.async_setup(self.hass)
        self.hass.config.skip_pip = True
        self.hass.config_entries = ConfigEntries(self.hass, {})
        await loader.async_get_custom_components(self.hass)
        self.assertTrue(await async_load_base_functionality(self.hass))
        self.assertTrue(await async_setup_component(self.hass, "homeassistant", {}))
        self.assertTrue(await async_setup_component(self.hass, "persistent_notification", {}))
        # Config flow deliberately rejects loopback for real installations.
        self.identity = f"flexa:127.0.0.1:{self.server.port}:1"
        for target in ("installation.endpoint_identity", "config_flow.endpoint_identity"):
            mock = patch(f"custom_components.airzone_flexa.{target}",
                         return_value=self.identity)
            mock.start()
            self.addCleanup(mock.stop)

    async def until(self, condition, *, timeout=15):
        async with asyncio.timeout(timeout):
            while not condition():
                await asyncio.sleep(.02)

    def entity_id(self, domain, suffix):
        entity_id = er.async_get(self.hass).async_get_entity_id(
            domain, DOMAIN, f"{self.identity}_{suffix}")
        self.assertIsNotNone(entity_id, f"Missing {domain}/{suffix}")
        return entity_id

    async def enroll(self, *, switch_id=None):
        manager = self.hass.config_entries
        flow = await manager.flow.async_init(DOMAIN, context={"source": "user"})
        self.assertEqual(flow["type"], "form")
        data = {"host": "127.0.0.1", "port": self.server.port, "device_id": 1,
                "zones": [str(z) for z in range(1, 7)], "confirmed_new": True}
        if switch_id is not None:
            self.hass.states.async_set(switch_id, "on")
            data["switch_id"] = switch_id
        result = await manager.flow.async_configure(flow["flow_id"], data)
        self.assertEqual(result["type"], "create_entry")
        entry = manager.async_entries(DOMAIN)[0]
        self.assertEqual(entry.state, ConfigEntryState.LOADED, entry.reason)
        self.addAsyncCleanup(self.unload, entry)
        await self.ready(entry)
        return entry

    async def unload(self, entry):
        if entry.state is ConfigEntryState.LOADED:
            self.assertTrue(await self.hass.config_entries.async_unload(entry.entry_id))

    async def ready(self, entry):
        await self.until(lambda: all(entry.runtime_data.zone_available(z) for z in range(1, 7)))
        self.assertEqual(entry.runtime_data.bridge.status, "normal")
        await self.hass.async_block_till_done()

    async def test_real_config_flow_platforms_reload_and_unload(self):
        entry = await self.enroll()
        runtime = entry.runtime_data
        registry = er.async_get(self.hass)
        entities = er.async_entries_for_config_entry(registry, entry.entry_id)
        ids = {e.unique_id: e.entity_id for e in entities}
        self.assertEqual(sum(e.domain == "climate" for e in entities), 6)
        self.assertEqual(sum(e.domain == "select" for e in entities), 1)
        self.assertEqual({e.unique_id for e in entities if e.domain == "button"},
                         {f"{self.identity}_maintenance_request",
                          f"{self.identity}_abandon_restoration"})
        self.assertEqual(self.hass.states.get(
            self.entity_id("button", "abandon_restoration")).state, "unavailable")
        self.assertEqual(sum(e.domain == "binary_sensor" for e in entities), 24)
        self.assertEqual(sum(e.domain == "sensor" for e in entities), 9 + 6 + 24 + 6 * 6)
        # Real HA state and registry contracts used by legacy consumers.
        for domain, suffix, expected in (
                ("sensor", "zone_state_word_1", "2054"),
                ("sensor", "zone_master_word_1", "1"),
                ("binary_sensor", "zone_enabled_1", "on"),
                ("binary_sensor", "zone_night_1", "off"),
                ("binary_sensor", "zone_schedules_disabled_1", "on")):
            self.assertEqual(self.hass.states.get(self.entity_id(domain, suffix)).state, expected)
        devices = dr.async_entries_for_config_entry(dr.async_get(self.hass), entry.entry_id)
        self.assertEqual(len(devices), 1)
        climate = next(e.entity_id for e in entities if e.domain == "climate"
                       and e.unique_id.endswith("_zone_1"))
        await self.hass.services.async_call("climate", "set_temperature",
            {"entity_id": climate, "temperature": 24.5}, blocking=True)
        self.assertEqual(self.server.words[259], 245)
        self.assertEqual(self.hass.states.get(climate).attributes["temperature"], 24.5)
        target = self.entity_id("sensor", "zone_target_1")
        self.assertEqual(float(self.hass.states.get(target).state), 24.5)
        self.assertFalse(runtime.auto_absence_enabled)
        self.assertFalse(runtime.notifications.service)
        self.assertTrue(await self.hass.config_entries.async_reload(entry.entry_id))
        self.assertTrue(runtime.closed)
        self.assertTrue(runtime.task.done())
        self.assertFalse(runtime.listeners)
        self.assertIsNone(runtime.remove_shutdown_job)
        await self.ready(entry)
        fresh = entry.runtime_data
        self.assertIsNot(fresh, runtime)
        self.assertEqual({e.unique_id: e.entity_id for e in
            er.async_entries_for_config_entry(registry, entry.entry_id)}, ids)
        self.assertEqual(self.hass.states.get(climate).attributes["temperature"], 24.5)
        self.assertGreater(fresh.manager.statistics.cumulative.successes, 0)
        await self.unload(entry)
        self.assertEqual(entry.state, ConfigEntryState.NOT_LOADED)
        self.assertTrue(fresh.closed)
        self.assertTrue(fresh.task.done())
        self.assertFalse(fresh.listeners)
        self.assertIsNone(fresh.remove_shutdown_job)
        before = len(self.server.requests)
        await asyncio.sleep(.4)
        self.assertEqual(len(self.server.requests), before)
        self.assertEqual(self.server.power_events, [])

    async def test_native_options_unit_mode_preserves_entry(self):
        entry = await self.enroll()
        old = entry.runtime_data
        registry = er.async_get(self.hass)
        ids = {e.unique_id: e.entity_id for e in
               er.async_entries_for_config_entry(registry, entry.entry_id)}
        flow = await self.hass.config_entries.options.async_init(entry.entry_id)
        self.assertEqual(flow["type"], "form")
        requested = {
            "read_mode": "unit", "transport_mode": "tcp",
            "detailed_diagnostics": False, "notification_service": "none",
            "inter_operation_delay_ms": 500.0}
        # A real recovery obligation must still block; preserve every selection.
        with patch.object(old, "_obligations_clear", return_value=False):
            blocked = await self.hass.config_entries.options.async_configure(
                flow["flow_id"], requested)
        self.assertEqual(blocked["type"], "form")
        self.assertEqual(blocked["errors"]["base"], "communication_change_blocked")
        self.assertNotIn("startup", old.manager.suspension_reasons)
        for key in blocked["data_schema"].schema:
            if key.schema in requested:
                self.assertEqual(key.description["suggested_value"], requested[key.schema])
        # A routine poll lock is transient. A first submission must wait for
        # its release rather than return the recovery-blocked error.
        async with old.poller.lock:
            submit = asyncio.create_task(self.hass.config_entries.options.async_configure(
                flow["flow_id"], requested))
            await asyncio.sleep(.1)
            self.assertFalse(submit.done())
        result = await submit
        self.assertEqual(result["type"], "create_entry")
        await self.until(lambda: entry.runtime_data is not None and entry.runtime_data is not old)
        self.assertTrue(old.closed)
        self.assertEqual(entry.runtime_data.poller.read_mode, "unit")
        self.assertEqual(entry.options["inter_operation_delay_ms"], 500)
        self.assertEqual(entry.runtime_data.transport.gap, .5)
        self.assertAlmostEqual(entry.runtime_data.poller.read_timeout, 4.3)
        self.assertEqual({e.unique_id: e.entity_id for e in
                          er.async_entries_for_config_entry(registry, entry.entry_id)}, ids)
        self.assertEqual(self.server.power_events, [])

    async def test_notification_selector_uses_registered_mobile_actions(self):
        from custom_components.airzone_flexa.config_flow import _notification_choices
        async def handler(call):
            pass
        self.hass.services.async_register("notify", "mobile_app_test_phone", handler)
        self.hass.services.async_register("notify", "not_mobile", handler)
        self.assertIn("notify.mobile_app_test_phone", _notification_choices(self.hass, ""))
        self.assertNotIn("notify.not_mobile", _notification_choices(self.hass, ""))
        self.assertEqual(_notification_choices(self.hass, "")[0], "none")
        self.assertIn("notify.mobile_app_removed",
                      _notification_choices(self.hass, "notify.mobile_app_removed"))
        entry = await self.enroll()
        manager = self.hass.config_entries
        for selected, stored in (("notify.mobile_app_test_phone", "notify.mobile_app_test_phone"),
                                 ("none", "")):
            old = entry.runtime_data
            flow = await manager.options.async_init(entry.entry_id)
            schema = flow["data_schema"]
            field = next(key for key in schema.schema if key.schema == "notification_service")
            import voluptuous as vol
            self.assertIsInstance(field, vol.Optional)
            result = await manager.options.async_configure(flow["flow_id"], {
                "read_mode": "burst", "transport_mode": "tcp",
                "detailed_diagnostics": False, "notification_service": selected})
            self.assertEqual(result["type"], "create_entry")
            await self.until(lambda: entry.runtime_data is not None and entry.runtime_data is not old)
            await self.ready(entry)
            self.assertEqual(entry.options["notification_service"], stored)
            self.assertEqual(entry.runtime_data.notifications.service, stored)
        self.assertEqual(self.server.power_events, [])

    async def test_real_transport_handoff_rtu_and_back(self):
        entry = await self.enroll()
        manager = self.hass.config_entries
        registry = er.async_get(self.hass)
        ids = {e.unique_id: e.entity_id for e in
               er.async_entries_for_config_entry(registry, entry.entry_id)}
        climate = self.entity_id("climate", "zone_1")
        for protocol, rtu in (("rtu_over_tcp", True), ("tcp", False)):
            old = entry.runtime_data
            flow = await manager.options.async_init(entry.entry_id)
            result = await manager.options.async_configure(flow["flow_id"], {
                "read_mode": "burst", "transport_mode": protocol,
                "detailed_diagnostics": False, "notification_service": "none",
                "inter_operation_delay_ms": 1000 if rtu else 200})
            self.assertEqual(result["type"], "form")
            self.assertEqual(result["step_id"], "transport")
            self.assertFalse(old.control_available)
            await self.until(lambda: not self.server.connections)
            before = len(self.server.requests)
            await asyncio.sleep(.4)
            self.assertEqual(len(self.server.requests), before)
            denied = await manager.options.async_configure(flow["flow_id"], {"confirmed": False})
            self.assertEqual(denied["type"], "form")
            self.assertEqual(len(self.server.requests), before)
            # Change the gateway only after old TCP connection has closed.
            self.server.rtu = rtu
            result = await manager.options.async_configure(flow["flow_id"], {"confirmed": True})
            self.assertEqual(result["type"], "create_entry")
            await self.until(lambda: entry.runtime_data is not None and entry.runtime_data is not old)
            await self.ready(entry)
            self.assertTrue(old.closed)
            self.assertEqual(entry.runtime_data.config.transport_mode, protocol)
            self.assertEqual(entry.runtime_data.transport.gap, 1.0 if rtu else .2)
            self.assertEqual(entry.options["inter_operation_delay_ms"], 1000 if rtu else 200)
            observed = self.server.requests[before:]
            self.assertGreaterEqual(len(observed), 2)
            self.assertTrue(all(b.time - a.time >= (.995 if rtu else .195)
                                for a, b in zip(observed, observed[1:])))
            self.assertFalse(entry.runtime_data.auto_absence_enabled)
            self.assertEqual({e.unique_id: e.entity_id for e in
                              er.async_entries_for_config_entry(registry, entry.entry_id)}, ids)
            self.assertTrue(all(req.function == 3 for req in self.server.requests[before:]))
            if rtu:
                self.assertTrue(self.server.rtu_requests)
                self.assertEqual(self.server.bad_crc, 0)
                await self.hass.services.async_call("climate", "set_temperature",
                    {"entity_id": climate, "temperature": 24.5}, blocking=True)
                self.assertEqual(self.server.words[259], 245)
                self.assertTrue(any(raw[1] == 6 for raw in self.server.rtu_requests))
                self.assertEqual(self.server.bad_crc, 0)
        self.assertEqual(self.server.words[259], 245)
        self.assertEqual(self.server.power_events, [])
        # Saving identical options must not suspend the current connection.
        runtime = entry.runtime_data
        flow = await manager.options.async_init(entry.entry_id)
        result = await manager.options.async_configure(flow["flow_id"], {
            "read_mode": "burst", "transport_mode": "tcp",
            "detailed_diagnostics": False, "notification_service": "none"})
        self.assertEqual(result["type"], "create_entry")
        self.assertIs(entry.runtime_data, runtime)
        self.assertTrue(runtime.control_available)

    async def test_backend_switch_and_rollback_preserve_entity_identity(self):
        from custom_components.airzone_flexa.diagnostics import async_get_config_entry_diagnostics
        from custom_components.airzone_flexa.tmodbus_client import TModbusTransport
        from custom_components.airzone_flexa.modbus_client import ModbusTransport
        entry = await self.enroll(switch_id="switch.flexa_simulator")
        registry = er.async_get(self.hass)
        self.entity_id("binary_sensor", "power_qualified")
        self.entity_id("binary_sensor", "power_restart_authorized")
        ids = {e.unique_id: e.entity_id for e in
               er.async_entries_for_config_entry(registry, entry.entry_id)}
        climate = self.entity_id("climate", "zone_1")
        self.assertIsInstance(entry.runtime_data.transport, ModbusTransport)
        for backend, expected_type in (("tmodbus", TModbusTransport),
                                       ("pymodbus", ModbusTransport)):
            old = entry.runtime_data
            flow = await self.hass.config_entries.options.async_init(entry.entry_id)
            result = await self.hass.config_entries.options.async_configure(
                flow["flow_id"], {"read_mode": "burst", "transport_mode": "tcp",
                    "modbus_backend": backend, "inter_operation_delay_ms": 200,
                    "notification_service": "none", "detailed_diagnostics": False,
                    "automatic_absence_recovery": True})
            self.assertEqual(result["type"], "create_entry")
            await self.until(lambda: entry.runtime_data is not None and entry.runtime_data is not old)
            await self.ready(entry)
            runtime = entry.runtime_data
            self.assertTrue(old.closed)
            self.assertIsInstance(runtime.transport, expected_type)
            self.assertEqual(runtime.config.modbus_backend, backend)
            self.assertFalse(runtime.auto_absence_enabled)
            self.assertFalse(entry.options["automatic_absence_recovery"])
            diagnostic = await async_get_config_entry_diagnostics(self.hass, entry)
            self.assertEqual(diagnostic["configuration"]["modbus_backend"], backend)
            self.assertEqual({e.unique_id: e.entity_id for e in
                er.async_entries_for_config_entry(registry, entry.entry_id)}, ids)
            target = 24.5 if backend == "tmodbus" else 23.5
            await self.hass.services.async_call("climate", "set_temperature",
                {"entity_id": climate, "temperature": target}, blocking=True)
            self.assertEqual(self.server.words[259], int(target*10))
        self.assertEqual(self.server.power_events, [])

    async def test_native_button_service_manual_repair_and_reload(self):
        entry = await self.enroll()
        runtime = entry.runtime_data
        button = self.entity_id("button", "maintenance_request")
        await self.hass.services.async_call("button", "press",
            {"entity_id": button}, blocking=True)
        await self.until(lambda: runtime.bridge.status == "await_manual_confirmation")
        checkpoint = await runtime.journals.checkpoints.load()
        self.assertIsNotNone(checkpoint)
        self.assertIsNotNone(runtime.bridge.issue_id)
        self.assertEqual(self.server.power_events, [])
        self.assertTrue(await self.hass.config_entries.async_reload(entry.entry_id))
        fresh = entry.runtime_data
        await self.until(lambda: fresh.bridge.status == "await_manual_confirmation")
        self.assertEqual(await fresh.journals.checkpoints.load(), checkpoint)
        issue = fresh.bridge.issue_id
        flow = await async_create_fix_flow(self.hass, issue,
            {"entry_id": entry.entry_id, "status": "await_manual_confirmation"})
        form = await flow.async_step_init()
        self.assertEqual(form["step_id"], "confirm")
        result = await flow.async_step_confirm({"action": "cancel", "confirmed": True})
        self.assertEqual(result["type"], "create_entry")
        await self.ready(entry)
        self.assertIsNone(await fresh.journals.checkpoints.load())
        self.assertIsNone(fresh.bridge.issue_id)
        self.assertFalse(any(r.function == 6 for r in self.server.requests))
        self.assertEqual(self.server.power_events, [])

    async def test_native_switch_reconfigure_preserves_identity_and_requires_repair(self):
        entry = await self.enroll()
        old = entry.runtime_data
        old_ids = {e.unique_id: e.entity_id for e in er.async_entries_for_config_entry(
            er.async_get(self.hass), entry.entry_id)}
        switch = "switch.flexa_simulator"
        self.hass.states.async_set(switch, "on")
        manager = self.hass.config_entries
        flow = await manager.flow.async_init(DOMAIN, context={
            "source": "reconfigure", "entry_id": entry.entry_id})
        self.assertEqual(flow["step_id"], "reconfigure")
        result = await manager.flow.async_configure(flow["flow_id"], {
            "switch_id": switch, "confirmed": True})
        self.assertEqual(result["type"], "abort")
        self.assertEqual(result["reason"], "reconfigure_successful")
        await self.until(lambda: entry.state is ConfigEntryState.LOADED
            and getattr(entry, "runtime_data", None) is not old
            and entry.runtime_data.bridge.status == "switch_intervention")
        fresh = entry.runtime_data
        self.assertTrue(old.closed)
        self.assertEqual(entry.unique_id, self.identity)
        self.assertEqual(await fresh.journals.power.raw_marker(),
                         {"pending": False, "switch_id": None})
        self.assertFalse(fresh.auto_absence_enabled)
        self.assertEqual(fresh.manager.suspension_reasons, {"startup"})
        self.assertFalse(fresh.control_available)
        new_ids = {e.unique_id: e.entity_id for e in er.async_entries_for_config_entry(
            er.async_get(self.hass), entry.entry_id)}
        self.assertTrue(all(new_ids[k] == v for k, v in old_ids.items()))
        issue = fresh.bridge.issue_id
        repair = await async_create_fix_flow(self.hass, issue, {
            "entry_id": entry.entry_id, "status": "switch_intervention"})
        form = await repair.async_step_init()
        self.assertEqual(form["step_id"], "confirm")
        self.assertFalse(repair.preview.can_use_switch)
        result = await repair.async_step_confirm({
            "action": "power_restored_manually", "confirmed": True})
        self.assertEqual(result["type"], "create_entry")
        # Switch repair retires the old identity, but deliberately leaves
        # startup suspended until the separate explicit retry. A successful
        # Repairs form is not the same as a completed startup.
        self.assertEqual(fresh.bridge.status, "switch_repaired")
        self.assertEqual(fresh.manager.suspension_reasons, {"startup"})
        self.assertFalse(fresh.control_available)
        self.assertFalse(any(fresh.zone_available(z) for z in range(1, 7)))
        self.assertEqual(await fresh.journals.power.raw_marker(),
                         {"pending": False, "switch_id": switch, "incoherent": True})
        self.assertIsNone(await fresh.journals.incidents.current_incident())
        self.assertEqual(self.server.power_events, [])
        retry_issue = fresh.bridge.issue_id
        self.assertIsNotNone(retry_issue)
        self.assertNotEqual(retry_issue, issue)
        retry = await async_create_fix_flow(self.hass, retry_issue, {
            "entry_id": entry.entry_id, "status": "switch_repaired"})
        form = await retry.async_step_init()
        self.assertEqual(form["step_id"], "confirm")
        result = await retry.async_step_confirm({"confirmed": True})
        self.assertEqual(result["type"], "create_entry")
        self.assertEqual(fresh.bridge.status, "degraded")
        self.assertNotIn("startup", fresh.manager.suspension_reasons)
        await self.until(lambda: all(fresh.zone_available(z) for z in range(1, 7)))
        self.assertEqual((await fresh.journals.power.raw_marker())["switch_id"], switch)
        self.assertFalse(fresh.guard.can_restart(fresh.power.clock()))
        self.assertEqual(self.server.power_events, [])
        self.assertFalse(any(r.function == 6 for r in self.server.requests))

    async def test_fc04_option_reload_and_rollback_are_silent(self):
        delivered = []
        async def handler(call) -> None:
            delivered.append(dict(call.data))
        self.hass.services.async_register("notify", "mobile_app_test_phone", handler)
        entry = await self.enroll()
        for enabled in (True, False):
            old = entry.runtime_data
            before = len(self.server.requests)
            flow = await self.hass.config_entries.options.async_init(entry.entry_id)
            result = await self.hass.config_entries.options.async_configure(flow["flow_id"], {
                "read_mode": "burst", "transport_mode": "tcp",
                "modbus_backend": "pymodbus", "read_only_fc04": enabled,
                "detailed_diagnostics": False, "notification_service": "notify.mobile_app_test_phone"})
            self.assertEqual(result["type"], "create_entry")
            await self.until(lambda old=old: entry.runtime_data is not None and entry.runtime_data is not old)
            await self.ready(entry)
            self.assertEqual(entry.runtime_data.config.read_only_fc04, enabled)
            self.assertEqual(entry.options["read_only_fc04"], enabled)
            requests = self.server.requests[before:]
            self.assertTrue(any(r.function == (4 if enabled else 3) and r.address == 9 for r in requests))
            self.assertTrue(all(r.address == 9 for r in requests if r.function == 4))
            self.assertFalse(any("recovery" in d.get("data", {}).get("tag", "") for d in delivered))

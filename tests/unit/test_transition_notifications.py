import unittest
from types import SimpleNamespace
from custom_components.airzone_flexa.supervision import TransitionNotifications


class NotificationTests(unittest.IsolatedAsyncioTestCase):
    async def test_automatic_retries_replace_progress_notification_with_attempt_count(self):
        delivered = []
        async def call(domain, service, data, **kwargs):
            delivered.append(data)
        hass = SimpleNamespace(config=SimpleNamespace(language="fr"),
                               services=SimpleNamespace(async_call=call))
        notifier = TransitionNotifications(hass, "notify.mobile_app_test")
        notifier.start()
        self.addAsyncCleanup(notifier.close)
        runtime = SimpleNamespace(startup=SimpleNamespace(recovery_executed=True), maintenance_task=None,
            bridge=SimpleNamespace(status=None),
            poller=SimpleNamespace(health=SimpleNamespace(tripped=False)),
            presence=SimpleNamespace(tracker=SimpleNamespace(records={})),
            guard=None, automatic=SimpleNamespace(retries=0, delays=(30, 60, 120, 240, 300),
                task=SimpleNamespace(done=lambda: False)))
        for status, retries in (("recovering", 0), ("recovering", 0),
                                ("waiting_retry", 0), ("recovering", 1),
                                ("waiting_retry", 1), ("retry_exhausted", 5),
                                ("recovering", 0), ("normal", 0)):
            runtime.bridge.status = status
            runtime.automatic.retries = retries
            notifier.observe(runtime)
        await notifier.queue.join()
        self.assertEqual(len(delivered), 7)
        self.assertIn("Aucune intervention", delivered[0]["message"])
        self.assertIn("1/6", delivered[0]["message"])
        self.assertIn("2/6", delivered[1]["message"])
        self.assertIn("2/6", delivered[2]["message"])
        self.assertIn("intervention Airzone est nécessaire (6/6)", delivered[4]["message"])
        self.assertIn("Pilotage rétabli", delivered[-1]["message"])
        self.assertTrue(all(d["data"]["tag"] == "airzone_flexa_recovery"
                            for d in delivered))

    async def test_initial_normal_silent_and_degraded_completion_explicit(self):
        delivered = []
        async def call(domain, service, data, **kwargs):
            delivered.append(data)
        hass = SimpleNamespace(config=SimpleNamespace(language="fr"),
                               services=SimpleNamespace(async_call=call))
        notifier = TransitionNotifications(hass, "notify.mobile_app_test")
        notifier.start()
        self.addAsyncCleanup(notifier.close)
        runtime = SimpleNamespace(startup=SimpleNamespace(recovery_executed=True), maintenance_task=None,
            bridge=SimpleNamespace(status="normal"),
            poller=SimpleNamespace(health=SimpleNamespace(tripped=False)),
            presence=SimpleNamespace(tracker=SimpleNamespace(records={})),
            guard=None, automatic=SimpleNamespace(retries=0, delays=(30, 60, 120, 240, 300),
                task=SimpleNamespace(done=lambda: False)))
        notifier.observe(runtime)
        runtime.bridge.status = "waiting_retry"
        notifier.observe(runtime)
        runtime.bridge.status = "degraded"
        notifier.observe(runtime)
        await notifier.queue.join()
        self.assertEqual(len(delivered), 2)
        self.assertIn("protection électrique dégradée", delivered[-1]["message"])

    async def test_obsolete_electrical_alert_does_not_override_recovery(self):
        delivered = []
        async def call(domain, service, data, **kwargs):
            delivered.append(data)
        hass = SimpleNamespace(config=SimpleNamespace(language="fr"),
                               services=SimpleNamespace(async_call=call))
        notifier = TransitionNotifications(hass, "notify.mobile_app_test")
        notifier.start()
        self.addAsyncCleanup(notifier.close)
        events = ["switch_degraded", "switch_recovered"]
        def drain():
            result = tuple(events)
            events.clear()
            return result
        guard = SimpleNamespace(electrically_qualified=lambda: True, drain_events=drain)
        runtime = SimpleNamespace(startup=SimpleNamespace(recovery_executed=True), maintenance_task=None,
            bridge=SimpleNamespace(status="recovering"),
            automatic=SimpleNamespace(retries=1, delays=(30, 60, 120, 240, 300),
                task=SimpleNamespace(done=lambda: False)),
            poller=SimpleNamespace(health=SimpleNamespace(tripped=False)),
            presence=SimpleNamespace(tracker=SimpleNamespace(records={})),
            guard=guard)
        notifier.observe(runtime)
        runtime.bridge.status = "degraded"
        notifier.observe(runtime)
        runtime.bridge.status = "normal"
        notifier.observe(runtime)
        await notifier.queue.join()
        self.assertFalse(any("perdue ou non confirmée" in d["message"] for d in delivered))
        self.assertEqual(delivered[-1]["data"]["tag"], "airzone_flexa_recovery")
        self.assertIn("Qualification électrique rétablie", delivered[-1]["message"])

    async def test_communication_and_zone_alerts_have_separate_replacement_tags(self):
        delivered = []
        async def call(domain, service, data, **kwargs):
            delivered.append(data)
        hass = SimpleNamespace(config=SimpleNamespace(language="fr"),
                               services=SimpleNamespace(async_call=call))
        notifier = TransitionNotifications(hass, "notify.mobile_app_test")
        notifier.start()
        self.addAsyncCleanup(notifier.close)
        record = SimpleNamespace(loss_count=0, open_loss_at=None, last_confirmed=True)
        runtime = SimpleNamespace(startup=SimpleNamespace(recovery_executed=True), maintenance_task=None,
            bridge=SimpleNamespace(status="normal"),
            automatic=SimpleNamespace(retries=0, delays=(30,),
                task=SimpleNamespace(done=lambda: True)),
            poller=SimpleNamespace(health=SimpleNamespace(tripped=False)),
            presence=SimpleNamespace(tracker=SimpleNamespace(records={1: record})),
            guard=None)
        notifier.observe(runtime)
        runtime.poller.health.tripped = True
        runtime.presence.tracker.records[1] = SimpleNamespace(
            loss_count=1, open_loss_at=1, last_confirmed=False)
        notifier.observe(runtime)
        runtime.poller.health.tripped = False
        runtime.presence.tracker.records[1] = SimpleNamespace(
            loss_count=1, open_loss_at=None, last_confirmed=True)
        notifier.observe(runtime)
        await notifier.queue.join()
        self.assertEqual([d["data"]["tag"] for d in delivered],
            ["airzone_flexa_communication", "airzone_flexa_zone_1",
             "airzone_flexa_communication", "airzone_flexa_zone_1"])

    async def test_clean_startup_and_reload_do_not_emit_recovery(self):
        delivered = []
        async def call(domain, service, data, **kwargs):
            delivered.append(data)
        hass = SimpleNamespace(config=SimpleNamespace(language="fr"),
                               services=SimpleNamespace(async_call=call))
        notifier = TransitionNotifications(hass, "notify.mobile_app_test")
        notifier.start()
        self.addAsyncCleanup(notifier.close)
        runtime = SimpleNamespace(startup=SimpleNamespace(recovery_executed=False),
            maintenance_task=None, bridge=SimpleNamespace(status="recovering"),
            automatic=SimpleNamespace(retries=0, delays=(30,), status="recovering",
                task=SimpleNamespace(done=lambda: False)),
            poller=SimpleNamespace(health=SimpleNamespace(tripped=False)),
            presence=SimpleNamespace(tracker=SimpleNamespace(records={})), guard=None)
        notifier.observe(runtime)
        runtime.automatic.task = SimpleNamespace(done=lambda: True)
        runtime.bridge.status = "normal"
        notifier.observe(runtime)
        await notifier.queue.join()
        self.assertEqual(delivered, [])
        runtime.bridge.status = "recovering"
        runtime.automatic.task = SimpleNamespace(done=lambda: False)
        notifier.observe(runtime)
        runtime.startup.recovery_executed = True
        runtime.automatic.task = SimpleNamespace(done=lambda: True)
        runtime.automatic.status = "normal"
        runtime.bridge.status = "normal"
        notifier.observe(runtime)
        await notifier.queue.join()
        self.assertEqual(len(delivered), 1)
        self.assertIn("Pilotage rétabli", delivered[0]["message"])
        self.assertIn("(1/2)", delivered[0]["message"])

    async def test_startup_error_is_not_silenced(self):
        delivered = []
        async def call(domain, service, data, **kwargs):
            delivered.append(data)
        hass = SimpleNamespace(config=SimpleNamespace(language="fr"),
                               services=SimpleNamespace(async_call=call))
        notifier = TransitionNotifications(hass, "notify.mobile_app_test")
        notifier.start()
        self.addAsyncCleanup(notifier.close)
        runtime = SimpleNamespace(startup=SimpleNamespace(recovery_executed=False),
            maintenance_task=None, bridge=SimpleNamespace(status="recovering"),
            automatic=SimpleNamespace(retries=0, delays=(30,), task=SimpleNamespace(done=lambda: False)),
            poller=SimpleNamespace(health=SimpleNamespace(tripped=False)),
            presence=SimpleNamespace(tracker=SimpleNamespace(records={})), guard=None)
        notifier.observe(runtime)
        runtime.bridge.status = "intervention_required"
        notifier.observe(runtime)
        await notifier.queue.join()
        self.assertEqual(len(delivered), 1)
        self.assertIn("intervention Airzone est nécessaire", delivered[0]["message"])

    async def test_manual_repair_after_automatic_mismatch_has_no_attempt_count(self):
        await self._assert_manual_completion_has_no_attempt_count("settings_recovery_required", 0)

    async def test_manual_repair_after_retry_exhaustion_has_no_attempt_count(self):
        await self._assert_manual_completion_has_no_attempt_count("retry_exhausted", 5)

    async def _assert_manual_completion_has_no_attempt_count(self, failure, retries):
        delivered = []

        async def call(_domain, _service, data, **_kwargs) -> None:
            delivered.append(data)

        hass = SimpleNamespace(config=SimpleNamespace(language="fr"),
                               services=SimpleNamespace(async_call=call))
        notifier = TransitionNotifications(hass, "notify.mobile_app_test")
        notifier.start()
        self.addAsyncCleanup(notifier.close)
        runtime = SimpleNamespace(startup=SimpleNamespace(recovery_executed=True),
            maintenance_task=None, bridge=SimpleNamespace(status="recovering"),
            automatic=SimpleNamespace(retries=retries, delays=(30, 60, 120, 240, 300),
                status="recovering", task=SimpleNamespace(done=lambda: False)),
            poller=SimpleNamespace(health=SimpleNamespace(tripped=False)),
            presence=SimpleNamespace(tracker=SimpleNamespace(records={})), guard=None)
        notifier.observe(runtime)
        runtime.automatic.task = SimpleNamespace(done=lambda: True)
        runtime.automatic.status = failure
        runtime.bridge.status = failure
        notifier.observe(runtime)
        self.assertIsNone(notifier.last_automatic_attempt)
        # Repairs publishes the terminal result directly, not recovering.
        runtime.bridge.status = "normal"
        notifier.observe(runtime)
        await notifier.queue.join()
        self.assertEqual(len(delivered), 3)
        self.assertIn(f"tentative {retries + 1}/6", delivered[0]["message"])
        self.assertIn("intervention Airzone est nécessaire", delivered[1]["message"])
        self.assertEqual(delivered[2]["message"], "Récupération terminée. Pilotage rétabli.")

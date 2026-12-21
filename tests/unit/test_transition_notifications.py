import unittest
from types import SimpleNamespace
from custom_components.airzone_flexa.supervision import TransitionNotifications


class NotificationTests(unittest.IsolatedAsyncioTestCase):
    async def test_automatic_retries_emit_one_progress_notification(self):
        delivered = []
        async def call(domain, service, data, **kwargs):
            delivered.append(data)
        hass = SimpleNamespace(config=SimpleNamespace(language="fr"),
                               services=SimpleNamespace(async_call=call))
        notifier = TransitionNotifications(hass, "notify.mobile_app_test")
        notifier.start()
        self.addAsyncCleanup(notifier.close)
        runtime = SimpleNamespace(bridge=SimpleNamespace(status=None),
            poller=SimpleNamespace(health=SimpleNamespace(tripped=False)),
            presence=SimpleNamespace(tracker=SimpleNamespace(records={})),
            guard=None)
        for status in ("recovering", "waiting_retry", "recovering", "waiting_retry",
                       "retry_exhausted", "recovering", "normal"):
            runtime.bridge.status = status
            notifier.observe(runtime)
        await notifier.queue.join()
        self.assertEqual(len(delivered), 4)
        self.assertIn("Aucune intervention", delivered[0]["message"])
        self.assertIn("intervention Airzone est nécessaire", delivered[1]["message"])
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
        runtime = SimpleNamespace(bridge=SimpleNamespace(status="normal"),
            poller=SimpleNamespace(health=SimpleNamespace(tripped=False)),
            presence=SimpleNamespace(tracker=SimpleNamespace(records={})),
            guard=None)
        notifier.observe(runtime)
        runtime.bridge.status = "waiting_retry"
        notifier.observe(runtime)
        runtime.bridge.status = "degraded"
        notifier.observe(runtime)
        await notifier.queue.join()
        self.assertEqual(len(delivered), 2)
        self.assertIn("protection électrique dégradée", delivered[-1]["message"])

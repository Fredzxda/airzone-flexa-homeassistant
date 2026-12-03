import unittest
from custom_components.airzone_flexa.command_manager import CommandManager
from custom_components.airzone_flexa.intervention import Intervention, InterventionResolver, operating_state


class Backend:
    def __init__(self):
        self.incident = Intervention("invalid_settings", "one")
        self.calls = []
        self.verified = False

    async def current_incident(self):
        return self.incident

    async def archive(self, incident):
        self.calls.append("archive")

    async def accept_live_settings(self, owner):
        self.calls.append("accept")

    async def verify_resolved(self, owner):
        return self.verified


class InterventionTests(unittest.IsolatedAsyncioTestCase):
    async def test_confirmation_required(self):
        manager = CommandManager(None)
        backend = Backend()
        with self.assertRaises(ValueError):
            await InterventionResolver(manager, backend).resolve("one", "abandon")
        self.assertEqual(backend.calls, [])

    async def test_stale_incident_refused(self):
        manager = CommandManager(None)
        backend = Backend()
        with self.assertRaises(ValueError):
            await InterventionResolver(manager, backend).resolve("old", "abandon", confirmed=True)
        self.assertEqual(backend.calls, [])

    async def test_abandon_requires_verification(self):
        manager = CommandManager(None)
        backend = Backend()
        resolver = InterventionResolver(manager, backend)
        self.assertFalse(await resolver.resolve("one", "abandon", confirmed=True))
        self.assertEqual(backend.calls, ["archive", "accept"])
        self.assertEqual(operating_state(manager), "intervention_required")
        backend.verified = True
        self.assertTrue(await resolver.resolve("one", "abandon", confirmed=True))
        self.assertEqual(operating_state(manager), "normal")

"""Read-only views and optional best-effort transition notifications."""
import asyncio
import logging
import re
from dataclasses import asdict

_LOGGER = logging.getLogger(__name__)


def valid_notification_service(value):
    return value == "" or (isinstance(value, str) and
        re.fullmatch(r"notify\.mobile_app_[a-z0-9_]+", value) is not None)


def supervision(runtime):
    """JSON-compatible, redacted diagnostic data. No I/O or raw journals."""
    guard = runtime.guard
    tracker = runtime.presence.tracker
    return {
        "status": runtime.bridge.status if runtime.bridge and runtime.bridge.status
                  else runtime.automatic.status,
        "control_available": runtime.control_available,
        "health": runtime.poller.health.state,
        "health_tripped": runtime.poller.health.tripped,
        "suspensions": sorted(runtime.manager.suspension_reasons),
        "retry_count": runtime.automatic.retries,
        "manual_maintenance_available": runtime.maintenance_available,
        "manual_absence_recovery_available": runtime._manual_absence_snapshot() is not None,
        "automatic_absence_recovery": {
            "enabled": runtime.auto_absence_enabled,
            "last_admission_result": runtime.absence_recovery_blocker,
            "evidence_state": runtime.absence_recovery.reason,
            "armed": runtime.absence_recovery.armed,
            "candidate_present": runtime.absence_recovery.candidate is not None,
            "attempt_consumed": runtime.absence_recovery.consumed,
            "consecutive_missed_probes": runtime.absence_recovery.missed_probes,
            "consecutive_zero_reads": runtime.absence_recovery.zero_reads,
        },
        "switch": None if guard is None else {
            "state": guard.state, "degraded": guard.degraded,
            "incoherent": guard.persisted_incoherence,
            "qualified": guard.electrically_qualified(),
            "restart_authorized": (runtime.control_available
                                   and guard.can_restart(runtime.power.clock())),
            "restart_guard_ready": guard.can_restart(runtime.power.clock()),
        },
        "zones": {str(zone): {
            **asdict(record), "available": runtime.zone_display_available(zone),
            "control_ready": runtime.zone_available(zone),
            "control_ready_seconds": round(runtime.control_seconds[zone], 3),
            "control_ready_rate": (None if not runtime.availability_elapsed else
                runtime.control_seconds[zone] / runtime.availability_elapsed),
            "command": runtime.command_attributes(zone),
            "display_available_seconds": round(runtime.availability_seconds[zone], 3),
            "display_availability_rate": (None if not runtime.availability_elapsed else
                runtime.availability_seconds[zone] / runtime.availability_elapsed),
            "events": [asdict(event) for event in tracker.events[zone]],
        } for zone, record in tracker.records.items()},
        "display_observation_seconds": round(runtime.availability_elapsed, 3),
        "statistics": {
            "session": runtime.manager.statistics.snapshot(),
            "cumulative": runtime.manager.statistics.cumulative_snapshot(),
        },
        "notifications_configured": bool(runtime.notifications.service),
    }


class TransitionNotifications:
    """One bounded delivery worker. Failures never affect control or recovery."""
    def __init__(self, hass, service=""):
        self.hass = hass
        self.service = service if valid_notification_service(service) else ""
        self.queue = asyncio.Queue(maxsize=32)
        self.task = None
        self.last_status = None
        self.last_tripped = None
        self.last_zones = {}

    def start(self):
        if self.service and self.task is None:
            self.task = asyncio.create_task(self._run())

    def _emit(self, message, french, *, tag=None):
        if self.task is None:
            return
        if getattr(self.hass.config, "language", "en").split("-")[0] == "fr":
            message = french
        try:
            self.queue.put_nowait((message, tag))
        except asyncio.QueueFull:
            _LOGGER.warning("Airzone notification queue full; dropping notification")

    def observe(self, runtime):
        status = runtime.bridge.status if runtime.bridge else None
        if status is not None and status != self.last_status:
            transient = {"recovering", "waiting_retry"}
            terminal = {"normal", "degraded"}
            if status in transient:
                if self.last_status not in transient:
                    self._emit("Automatic recovery in progress. No action required.",
                               "Récupération automatique en cours. Aucune intervention nécessaire.",
                               tag="airzone_flexa_recovery")
            elif status not in terminal:
                self._emit("Recovery requires attention (" + status + "). Open Home Assistant Repairs.",
                           "Une intervention Airzone est nécessaire (" + status + "). Ouvrez Réparations dans Home Assistant.",
                           tag="airzone_flexa_recovery")
            elif self.last_status is not None and self.last_status not in terminal:
                if status == "degraded":
                    self._emit("Control restored; electrical protection degraded.",
                               "Pilotage rétabli ; protection électrique dégradée.",
                               tag="airzone_flexa_recovery")
                else:
                    self._emit("Recovery completed. Control resumed.",
                               "Récupération terminée. Pilotage rétabli.",
                               tag="airzone_flexa_recovery")
            self.last_status = status
        tripped = runtime.poller.health.tripped
        if tripped != self.last_tripped:
            if tripped:
                self._emit("Communication or all configured zones lost; control suspended.",
                           "Communication ou toutes les zones perdues ; pilotage suspendu.")
            elif self.last_tripped:
                self._emit("Communication health recovered.", "Communication rétablie.")
            self.last_tripped = tripped
        for zone, record in runtime.presence.tracker.records.items():
            previous = self.last_zones.get(zone)
            if previous is not None:
                if record.loss_count > previous.loss_count:
                    self._emit(f"Zone {zone}: Tacto loss confirmed.", f"Zone {zone} : perte du Tacto confirmée.")
                if (previous.open_loss_at is not None and record.open_loss_at is None
                        and record.last_confirmed is True):
                    self._emit(f"Zone {zone}: Tacto returned.", f"Zone {zone} : Tacto de nouveau présent.")
            self.last_zones[zone] = record
        if runtime.guard is not None:
            for event in runtime.guard.drain_events():
                if event == "switch_degraded":
                    self._emit("Electrical qualification lost or unconfirmed. Automatic power cuts inhibited.",
                               "Qualification électrique perdue ou non confirmée. Coupures automatiques interdites.",
                               tag="airzone_flexa_electrical")
                elif event == "switch_recovered":
                    self._emit("Power switch qualification recovered.", "Qualification électrique rétablie.",
                               tag="airzone_flexa_electrical")

    async def _run(self):
        domain, service = self.service.split(".", 1)
        while True:
            message, tag = await self.queue.get()
            try:
                async with asyncio.timeout(10):
                    payload = {"title": "Airzone Flexa", "message": message}
                    if tag is not None:
                        payload["data"] = {"tag": tag}
                    await self.hass.services.async_call(domain, service, payload, blocking=True)
            except Exception:
                _LOGGER.warning("Airzone mobile notification could not be delivered")
            finally:
                self.queue.task_done()

    async def close(self):
        if self.task is not None:
            self.task.cancel()
            try:
                await self.task
            except asyncio.CancelledError:
                pass
            self.task = None
        while not self.queue.empty():
            self.queue.get_nowait()
            self.queue.task_done()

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
        "max_retries": len(runtime.automatic.delays),
        "max_automatic_attempts": 1 + len(runtime.automatic.delays),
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
        self.last_progress = None
        self.last_automatic_attempt = None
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
        automatic = runtime.automatic
        active = automatic.task is not None and not automatic.task.done()
        maximum = 1 + len(automatic.delays)
        attempt = min(maximum, 1 + automatic.retries)
        transient = {"recovering", "waiting_retry"}
        terminal = {"normal", "degraded"}
        actual_recovery = runtime.startup.recovery_executed
        if status in transient:
            if active and (actual_recovery or status == "waiting_retry"):
                self.last_automatic_attempt = (attempt, maximum)
                progress = (status, attempt, maximum)
                if progress != self.last_progress:
                    if status == "waiting_retry":
                        self._emit(
                            f"Automatic recovery: attempt {attempt}/{maximum} incomplete. Waiting for attempt {min(attempt+1, maximum)}/{maximum}. No action required.",
                            f"Récupération automatique : tentative {attempt}/{maximum} non aboutie. En attente de la tentative {min(attempt+1, maximum)}/{maximum}. Aucune intervention nécessaire.",
                            tag="airzone_flexa_recovery")
                    else:
                        self._emit(f"Automatic recovery: attempt {attempt}/{maximum}. No action required.",
                                   f"Récupération automatique : tentative {attempt}/{maximum}. Aucune intervention nécessaire.",
                                   tag="airzone_flexa_recovery")
                    self.last_progress = progress
            elif not active and runtime.maintenance_task is not None and not runtime.maintenance_task.done() and self.last_progress is None:
                self.last_automatic_attempt = None
                self.last_progress = ("manual",)
                self._emit("Reset and restoration in progress. No action required.",
                           "Réinitialisation et restauration en cours. Aucune intervention nécessaire.",
                           tag="airzone_flexa_recovery")
        elif status is not None and status != self.last_status:
            if status not in terminal:
                count = (f" ({attempt}/{maximum})" if status == "retry_exhausted" else "")
                self._emit("Recovery requires attention" + count + " (" + status + "). Open Home Assistant Repairs.",
                           "Une intervention Airzone est nécessaire" + count + " (" + status + "). Ouvrez Réparations dans Home Assistant.",
                           tag="airzone_flexa_recovery")
            elif (self.last_status is not None and self.last_status not in terminal
                  and (actual_recovery or self.last_progress is not None
                       or self.last_status not in transient)):
                completed_attempt = self.last_automatic_attempt
                # A repair after a published failure is not completion of the
                # previous automatic task, even if recovery_executed is latched.
                if (completed_attempt is None and actual_recovery
                        and self.last_status in transient
                        and automatic.task is not None and not active
                        and automatic.status in terminal
                        and self.last_progress != ("manual",)):
                    completed_attempt = (attempt, maximum)
                count = ("" if completed_attempt is None else
                         " (" + "/".join(map(str, completed_attempt)) + ")")
                if status == "degraded":
                    self._emit("Control restored" + count + "; electrical protection not yet qualified.",
                               "Pilotage rétabli" + count + " ; protection électrique dégradée, requalification en attente.",
                               tag="airzone_flexa_recovery")
                else:
                    self._emit("Recovery completed" + count + ". Control resumed.",
                               "Récupération terminée" + count + ". Pilotage rétabli.",
                               tag="airzone_flexa_recovery")
            elif status == "normal" and self.last_status == "degraded":
                self._emit("Recovery completed. Electrical qualification restored.",
                           "Récupération terminée. Qualification électrique rétablie.",
                           tag="airzone_flexa_recovery")
            self.last_progress = None
            self.last_automatic_attempt = None
        if status is not None:
            self.last_status = status
        tripped = runtime.poller.health.tripped
        if tripped != self.last_tripped:
            if tripped:
                self._emit("Communication or all configured zones lost; control suspended.",
                           "Communication ou toutes les zones perdues ; pilotage suspendu.",
                           tag="airzone_flexa_communication")
            elif self.last_tripped:
                self._emit("Communication health recovered.", "Communication rétablie.",
                           tag="airzone_flexa_communication")
            self.last_tripped = tripped
        for zone, record in runtime.presence.tracker.records.items():
            previous = self.last_zones.get(zone)
            if previous is not None:
                if record.loss_count > previous.loss_count:
                    self._emit(f"Zone {zone}: Tacto loss confirmed.", f"Zone {zone} : perte du Tacto confirmée.",
                               tag=f"airzone_flexa_zone_{zone}")
                if (previous.open_loss_at is not None and record.open_loss_at is None
                        and record.last_confirmed is True):
                    self._emit(f"Zone {zone}: Tacto returned.", f"Zone {zone} : Tacto de nouveau présent.",
                               tag=f"airzone_flexa_zone_{zone}")
            self.last_zones[zone] = record
        if runtime.guard is not None:
            events = runtime.guard.drain_events()
            for event in events:
                # Ignore obsolete queued alerts after the underlying condition
                # has already recovered, or recovery events invalidated since.
                if event == "switch_degraded" and not runtime.guard.electrically_qualified():
                    self._emit("Electrical qualification lost or unconfirmed. Automatic power cuts inhibited.",
                               "Qualification électrique perdue ou non confirmée. Coupures automatiques interdites.",
                               tag="airzone_flexa_electrical")
                elif event == "switch_recovered" and runtime.guard.electrically_qualified():
                    self._emit("Power switch qualification recovered.", "Qualification électrique rétablie.",
                               tag="airzone_flexa_electrical")

    def restoration_abandoned(self):
        # Do not let the next normal publication describe abandonment as a
        # verified successful restoration.
        self.last_status = "normal"
        self.last_progress = None
        self.last_automatic_attempt = None
        self._emit("Restoration abandoned by operator. Saved settings archived; live polling resumes.",
                   "Restauration abandonnée manuellement. Consignes archivées ; reprise des lectures réelles.",
                   tag="airzone_flexa_recovery")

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

"""Native zone-by-zone selection; no settings write before final confirmation."""
import logging
from decimal import Decimal, InvalidOperation

import voluptuous as vol
from homeassistant.components.repairs import RepairsFlow

from .registers import ENABLED_MASK, NIGHT_MASK
from .restoration import ZoneSettings

_LOGGER = logging.getLogger(__name__)


def _describe(settings):
    if settings is None:
        return "—"
    return (f"{settings.target / 10:.1f} °C | "
            f"{int(bool(settings.state & ENABLED_MASK))} | "
            f"{int(bool(settings.state & NIGHT_MASK))}")


def _custom(live, data):
    if set(data) != {"target", "enabled", "night"}:
        raise ValueError("Incomplete custom settings")
    if type(data["enabled"]) is not bool or type(data["night"]) is not bool:
        raise ValueError("Invalid zone state")
    if type(data["target"]) not in (int, float):
        raise ValueError("Invalid temperature")
    try:
        target = Decimal(str(data["target"])) * 10
        if not target.is_finite() or target != target.to_integral_value():
            raise ValueError("Temperature must use tenths")
        word = int(target)
    except (InvalidOperation, OverflowError) as err:
        raise ValueError("Invalid temperature") from err
    state = live.state & ~(ENABLED_MASK | NIGHT_MASK)
    if data["enabled"]:
        state |= ENABLED_MASK
    if data["night"]:
        state |= NIGHT_MASK
    return ZoneSettings(live.zone, live.minimum, live.maximum, word, state)


class SettingsRepairFlow(RepairsFlow):
    def __init__(self, bridge, issue_id, status):
        self.bridge = bridge
        self.expected_issue_id = issue_id
        self.status = status
        self.preview = None
        self.live = ()
        self.chosen = []
        self.custom_pending = False

    async def async_step_init(self, user_input=None):
        if self.preview is not None:
            return self._next()
        try:
            self.preview = await self.bridge.preview(self.expected_issue_id, self.status)
        except Exception:
            _LOGGER.debug("Settings repair preview unavailable", exc_info=True)
            return self.async_abort(reason="unavailable")
        self.live = tuple(self.preview.live if hasattr(self.preview, "live")
                          else self.preview.settings)
        if self.preview.approved is not None:
            self.chosen = list(self.preview.approved)
        return self._next()

    def _candidates(self):
        live = self.live[len(self.chosen)]
        sources = {}
        for key, name in (("1", "checkpoint"), ("2", "legacy")):
            values = getattr(self.preview, name, None)
            candidate = next((z for z in values or () if z.zone == live.zone), None)
            # Do not offer saved limits that cannot be restored by this repair.
            if candidate is not None and (candidate.minimum, candidate.maximum) == (
                    live.minimum, live.maximum):
                sources[key] = candidate
        sources["3"] = live
        return live, sources

    def _zone_form(self, errors=None):
        live, sources = self._candidates()
        return self.async_show_form(step_id="zone",
            data_schema=vol.Schema({vol.Required("source"): vol.In([*sources, "4"])}),
            description_placeholders={"zone": str(live.zone),
                "minimum": f"{live.minimum / 10:.1f}",
                "maximum": f"{live.maximum / 10:.1f}",
                "checkpoint": _describe(sources.get("1")),
                "checkpoint_switch": (getattr(self.preview, "checkpoint_switch", None)
                                      or "—"),
                "current_switch": (getattr(self.preview, "current_switch", None)
                                   or "—"),
                "legacy": _describe(sources.get("2")),
                "live": _describe(live)}, errors=errors)

    def _custom_form(self, errors=None):
        live, _ = self._candidates()
        return self.async_show_form(step_id="custom", data_schema=vol.Schema({
            vol.Required("target", default=live.target / 10): vol.All(
                vol.Coerce(float), vol.Range(min=live.minimum / 10, max=live.maximum / 10)),
            vol.Required("enabled", default=bool(live.state & ENABLED_MASK)): bool,
            vol.Required("night", default=bool(live.state & NIGHT_MASK)): bool,
        }), description_placeholders={"zone": str(live.zone),
            "minimum": f"{live.minimum / 10:.1f}", "maximum": f"{live.maximum / 10:.1f}"},
            errors=errors)

    def _confirm_form(self, errors=None):
        summary = "\n".join(f"{z.zone}: {_describe(z)}" for z in self.chosen)
        step = "resume" if self.preview.approved is not None else "confirm"
        placeholders = {"mode": str(self.preview.mode), "settings": summary}
        if self.preview.superseded is not None:
            step = "reapprove"
            old_mode, old_settings = self.preview.superseded
            placeholders.update(old_mode=str(old_mode), old_settings="\n".join(
                f"{z.zone}: {_describe(z)}" for z in old_settings))
        return self.async_show_form(step_id=step,
            data_schema=vol.Schema({vol.Required("confirmed", default=False): bool}),
            description_placeholders=placeholders, errors=errors)

    def _next(self):
        if self.preview.approved is not None or len(self.chosen) == len(self.live):
            return self._confirm_form()
        return self._custom_form() if self.custom_pending else self._zone_form()

    async def async_step_zone(self, user_input=None):
        if self.preview is None:
            return await self.async_step_init()
        if self.preview.approved is not None or len(self.chosen) >= len(self.live) or self.custom_pending:
            return self._next()
        if user_input is None:
            return self._zone_form()
        _, sources = self._candidates()
        source = user_input.get("source")
        if type(source) is not str or source not in (*sources, "4"):
            return self._zone_form({"source": "invalid_source"})
        if source == "4":
            self.custom_pending = True
        else:
            self.chosen.append(sources[source])
        return self._next()

    async def async_step_custom(self, user_input=None):
        if self.preview is None:
            return await self.async_step_init()
        if not self.custom_pending or self.preview.approved is not None:
            return self._next()
        if user_input is None:
            return self._custom_form()
        try:
            live, _ = self._candidates()
            settings = _custom(live, user_input)
        except (ValueError, TypeError):
            return self._custom_form({"base": "invalid_settings"})
        self.chosen.append(settings)
        self.custom_pending = False
        return self._next()

    async def async_step_confirm(self, user_input=None):
        if self.preview is None:
            return await self.async_step_init()
        if len(self.chosen) != len(self.live) or self.custom_pending:
            return self._next()
        if user_input is None:
            return self._confirm_form()
        if user_input.get("confirmed") is not True:
            return self._confirm_form({"confirmed": "confirmation_required"})
        try:
            changed = await self.bridge.apply(self.expected_issue_id, self.status,
                confirmed=True, preview=self.preview,
                settings=None if self.preview.approved is not None else tuple(self.chosen))
        except Exception:
            _LOGGER.debug("Settings repair action refused or failed", exc_info=True)
            return self.async_abort(reason="unavailable")
        if not changed:
            return self._confirm_form({"base": "still_blocked"})
        return self.async_create_entry(data={})

    async def async_step_reapprove(self, user_input=None):
        if self.preview is None or self.preview.superseded is None:
            return self.async_abort(reason="unavailable")
        return await self.async_step_confirm(user_input)

    async def async_step_resume(self, user_input=None):
        if self.preview is None or self.preview.approved is None:
            return self.async_abort(reason="unavailable")
        return await self.async_step_confirm(user_input)

"""Read historical settings as candidates, never as executable checkpoints."""
from dataclasses import dataclass

from .recovery_checkpoint import RecoveryCheckpoint
from .restoration import ZoneSettings


@dataclass(frozen=True)
class HistoricalSettings:
    settings: tuple[ZoneSettings, ...]
    switch_id: str | None
    mode: int


def historical_settings(data, *, controller_id, zones):
    """Validate the original snapshot; discard all execution-stage authority.

    The saved identity is used only to validate the original serialization.
    The configured controller identity and zone list are never substituted.
    No RecoveryCheckpoint is returned to the caller.
    """
    if not isinstance(data, dict) or set(data) != {
            "version", "controller_id", "switch_id", "mode", "settings",
            "stage", "recovery_id"}:
        raise ValueError("Invalid historical snapshot structure")
    original_switch = data["switch_id"]
    if original_switch is not None and (not isinstance(original_switch, str)
                                        or not original_switch.startswith("switch.")
                                        or len(original_switch) <= len("switch.")):
        raise ValueError("Invalid historical switch identity")
    if not isinstance(data["settings"], list) or any(
            not isinstance(z, dict) or set(z) != {
                "zone", "minimum", "maximum", "target", "state"}
            or any(type(value) is not int for value in z.values())
            for z in data["settings"]):
        raise ValueError("Invalid historical zone settings")
    saved = RecoveryCheckpoint.restore(data, controller_id=controller_id,
        switch_id=original_switch, zones=zones)
    return HistoricalSettings(tuple(sorted(saved.settings, key=lambda z: z.zone)),
                              saved.switch_id, saved.mode)

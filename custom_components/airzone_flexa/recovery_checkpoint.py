"""Validated immutable recovery checkpoint; no hardware side effects."""
from dataclasses import asdict, dataclass, replace, field
from uuid import uuid4, UUID
from .restoration import ZoneSettings, plan

STAGES = ("prepared", "power_started", "power_restored", "enable",
          "minimum", "maximum", "restore_target", "restore_state", "verify")


@dataclass(frozen=True)
class RecoveryCheckpoint:
    controller_id: str
    switch_id: str | None
    mode: int
    settings: tuple[ZoneSettings, ...]
    stage: str = "prepared"
    recovery_id: str = field(default_factory=lambda: uuid4().hex)

    def __post_init__(self):
        if not isinstance(self.recovery_id, str) or UUID(self.recovery_id).hex != self.recovery_id:
            raise ValueError("Invalid recovery identity")
        if not isinstance(self.controller_id, str) or not self.controller_id.strip():
            raise ValueError("Missing controller identity")
        if self.switch_id is not None and (not isinstance(self.switch_id, str) or not self.switch_id.strip()):
            raise ValueError("Missing switch identity")
        if type(self.mode) is not int or self.mode not in (1, 3, 4):
            raise ValueError("Invalid recovery mode")
        if self.stage not in STAGES:
            raise ValueError("Invalid recovery stage")
        if type(self.settings) is not tuple:
            raise ValueError("Expected immutable settings")
        plan(self.settings)
        for z in self.settings:
            if any(type(v) is not int for v in asdict(z).values()):
                raise ValueError("Invalid register type")

    def advance(self, stage):
        if STAGES.index(stage) != STAGES.index(self.stage) + 1:
            raise ValueError("Invalid recovery transition")
        return replace(self, stage=stage)

    def export(self):
        return {"version": 1, "controller_id": self.controller_id,
                "switch_id": self.switch_id, "mode": self.mode,
                "settings": [asdict(z) for z in self.settings], "stage": self.stage,
                "recovery_id": self.recovery_id}

    @classmethod
    def restore(cls, data, *, controller_id, switch_id, zones):
        if type(data["version"]) is not int or data["version"] != 1:
            raise ValueError("Unsupported recovery version")
        if data["controller_id"] != controller_id or data["switch_id"] != switch_id:
            raise ValueError("Recovery identity mismatch")
        settings = tuple(ZoneSettings(**z) for z in data["settings"])
        if tuple(sorted(z.zone for z in settings)) != tuple(sorted(zones)):
            raise ValueError("Recovery zone mismatch")
        return cls(controller_id, switch_id, data["mode"], settings, data["stage"], data["recovery_id"])

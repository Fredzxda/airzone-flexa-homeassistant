"""Versioned presence snapshots, independent of Home Assistant."""
from dataclasses import asdict, fields, replace
import math

from .presence import ZonePresence, LossEvent, HISTORY_LIMIT


def export_history(tracker):
    return {"version": 2, "zones": list(tracker.zones),
            "maintenance": tracker.maintenance,
            "records": {str(z): asdict(r) for z, r in tracker.records.items()},
            "events": {str(z): [asdict(e) for e in events]
                       for z, events in tracker.events.items()}}


def restore_history(tracker, data):
    if type(data["version"]) is not int or data["version"] not in (1, 2):
        raise ValueError("Unsupported presence history")
    if data["zones"] != list(tracker.zones):
        raise ValueError("Configured zones changed")
    if type(data["maintenance"]) is not bool:
        raise ValueError("Invalid maintenance flag")
    if set(data["records"]) != {str(z) for z in tracker.zones}:
        raise ValueError("Invalid presence zones")
    records = {}
    for z in tracker.zones:
        raw = data["records"][str(z)]
        if set(raw) != {f.name for f in fields(ZonePresence)}:
            raise ValueError("Invalid presence fields")
        r = ZonePresence(**raw)
        if r.state not in ("unknown", "maintenance", "present", "absent"):
            raise ValueError("Invalid presence state")
        if r.last_confirmed is not None and type(r.last_confirmed) is not bool:
            raise ValueError("Invalid confirmed presence")
        if type(r.loss_count) is not int or r.loss_count < 0:
            raise ValueError("Invalid loss count")
        for value in (r.last_confirmed_at, r.last_loss_at, r.last_return_at,
                      r.last_loss_duration, r.open_loss_at):
            if value is not None and (type(value) not in (int, float)
                                      or not math.isfinite(value) or value < 0):
                raise ValueError("Invalid presence timestamp")
        if (r.last_confirmed is None) != (r.last_confirmed_at is None):
            raise ValueError("Incomplete confirmed presence")
        if r.open_loss_at is not None and (
                r.last_confirmed is not False or r.loss_count == 0
                or r.open_loss_at != r.last_loss_at):
            raise ValueError("Invalid open loss")
        records[z] = replace(r, state="unknown")
    events = {}
    if data["version"] == 2 and set(data["events"]) != {str(z) for z in tracker.zones}:
        raise ValueError("Invalid event zones")
    for z, r in records.items():
        if data["version"] == 1:
            # Only a known open incident can be reconstructed without guessing.
            events[z] = (() if r.open_loss_at is None else
                         (LossEvent(r.loss_count, r.open_loss_at),))
            continue
        raw_events = data["events"][str(z)]
        if not isinstance(raw_events, list) or len(raw_events) > HISTORY_LIMIT:
            raise ValueError("Invalid event history length")
        items = []
        previous = 0
        for raw in raw_events:
            e = LossEvent(**raw)
            if type(e.number) is not int or not previous < e.number <= r.loss_count:
                raise ValueError("Invalid event number")
            for value in (e.lost_at, e.returned_at):
                if value is not None and (type(value) not in (int, float)
                                          or not math.isfinite(value) or value < 0):
                    raise ValueError("Invalid event timestamp")
            if e.lost_at is None:
                raise ValueError("Missing loss timestamp")
            if e.returned_at is None and (e.number != r.loss_count or e.lost_at != r.open_loss_at):
                raise ValueError("Invalid open event")
            previous = e.number
            items.append(e)
        if r.open_loss_at is not None and (not items or items[-1].returned_at is not None):
            raise ValueError("Missing open event")
        events[z] = tuple(items)
    tracker.events = events
    tracker.records = records
    tracker.maintenance = data["maintenance"]

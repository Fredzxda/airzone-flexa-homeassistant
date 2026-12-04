"""Recognize well-formed electrical identity evidence without authorizing ON."""


def valid_switch_id(value):
    return value is None or (isinstance(value, str)
                             and value.startswith("switch.")
                             and len(value) > len("switch."))


def mismatched_marker(marker, switch_id):
    """True for a known, structurally valid marker belonging to another identity.

    A clean marker, including a previous installation without a switch,
    permits only manual identity verification. It is not an ON obligation.
    """
    if (not isinstance(marker, dict)
            or not {"pending", "switch_id"} <= marker.keys()
            or marker.keys() - {"pending", "switch_id", "incoherent"}
            or type(marker["pending"]) is not bool
            or type(marker.get("incoherent", False)) is not bool
            or not valid_switch_id(marker["switch_id"])
            or not valid_switch_id(switch_id)
            or marker["switch_id"] == switch_id):
        return False
    if marker["pending"] or marker.get("incoherent", False):
        return (marker["switch_id"] is not None
                and not (marker["pending"] and marker.get("incoherent", False)))
    return True

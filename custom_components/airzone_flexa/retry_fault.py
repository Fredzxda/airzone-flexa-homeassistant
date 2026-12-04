"""Explicit transient fault marker, independent of HA and transport."""
class TransientRecoveryFailure(Exception):
    """Retrying the existing recovery may succeed; never authorizes a new cut."""

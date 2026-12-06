"""Explicit installation identity and one-use initial provisioning authority.

Flexa has no verified hardware serial in the supported register map. The
identity is an operator-confirmed fixed IP/port/device binding, not a proof
of physical hardware uniqueness. Never silently rebind an existing entry.
"""
from ipaddress import ip_address
from uuid import uuid4, UUID

from .journal_inventory import JournalInventory
from .registers import SYSTEM_MODE, MODE_MASK, ZONE_PRESENCE, presence_mask
from .verified_store import VerifiedStore, StorageError


def endpoint_identity(host, port, device_id):
    ip = ip_address(host)
    if ip.is_unspecified or ip.is_multicast or ip.is_loopback or ip.is_link_local:
        raise ValueError("A fixed unicast controller IP is required")
    if type(port) is not int or not 1 <= port <= 65535:
        raise ValueError("Invalid port")
    if type(device_id) is not int or not 1 <= device_id <= 247:
        raise ValueError("Invalid device ID")
    return f"flexa:{ip.compressed}:{port}:{device_id}"


def binding_valid(config):
    try:
        return config.controller_id == endpoint_identity(
            config.host, config.port, config.device_id)
    except ValueError:
        return False


async def validate_connection(transport, zones):
    """Bounded read-only validation; no power command or settings change."""
    word = await transport.read(ZONE_PRESENCE)
    mode = await transport.read(SYSTEM_MODE)
    mask = presence_mask(zones)
    if not mask or word & mask != mask or mode & MODE_MASK not in (0, 1, 3, 4):
        raise ValueError("Configured zones or mode not confirmed")


def _ticket(hass, token, *, strict=False):
    if not isinstance(token, str) or UUID(token).hex != token:
        raise ValueError("Invalid provisioning token")
    return VerifiedStore(hass, 1, f"airzone_flexa.provision.{token}",
                         require_existing=strict)


def _scope(config):
    return {"controller_id": config.controller_id, "host": config.host,
            "port": config.port, "device_id": config.device_id,
            "zones": list(config.zones), "switch_id": config.switch_id}


async def authorize_new(hass, config, *, confirmed=False):
    if confirmed is not True or not binding_valid(config):
        raise ValueError("Explicit fixed controller binding required")
    token = uuid4().hex
    await _ticket(hass, token, strict=True).create_missing(
        {"scope": _scope(config), "claimed_entry": None})
    return token


async def provision_once(hass, entry_id, config, token):
    """Consume authority before touching journals. Never retry provisioning.

    If interrupted after claiming, the normal recovery workflow sees an
    incomplete inventory. A lost ticket is not new-installation authority.
    """
    if not binding_valid(config):
        raise StorageError("Installation binding changed")
    store = _ticket(hass, token)
    payload = await store.async_load()
    if payload is None:
        return False
    if set(payload) != {"scope", "claimed_entry"} or not isinstance(payload["scope"], dict):
        raise StorageError("Invalid provisioning authority")
    scope = _scope(config)
    if payload["claimed_entry"] is not None:
        if payload["claimed_entry"] != entry_id:
            raise StorageError("Provisioning authority belongs to another entry")
        # A claimed ticket is never authority to provision again. Permit only
        # switch changes; startup compares the untouched old power marker and
        # requires the existing explicit electrical identity repair.
        if {k: v for k, v in payload["scope"].items() if k != "switch_id"} != {
                k: v for k, v in scope.items() if k != "switch_id"}:
            raise StorageError("Provisioned endpoint or zones changed")
        return False
    if payload["scope"] != scope:
        raise StorageError("Provisioning scope changed")
    strict = _ticket(hass, token, strict=True)
    await strict.replace_payload({**payload, "claimed_entry": entry_id}, expected=payload)
    inventory = JournalInventory(hass, entry_id, controller_id=config.controller_id)
    await inventory.provision_new(switch_id=config.switch_id, confirmed_new=True)
    return True

"""Which camera belongs to which config entry."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr, issue_registry as ir

from .const import CONF_LOCAL_UDID, CONF_MODE, DOMAIN, MODE_FULL_LOCAL

if TYPE_CHECKING:
    from .coordinator import AiwitConfigEntry, AiwitData

_LOGGER = logging.getLogger(__name__)


def loaded_data(entry: AiwitConfigEntry) -> AiwitData | None:
    """Return what the entry runs, None while it is not set up."""
    if entry.state not in (ConfigEntryState.LOADED, ConfigEntryState.SETUP_IN_PROGRESS):
        return None
    return getattr(entry, "runtime_data", None)


def known_udids(hass: HomeAssistant, entry: ConfigEntry) -> list[str]:
    """Return the cameras that the entry has registered as devices."""
    return [
        identifier
        for device in dr.async_entries_for_config_entry(
            dr.async_get(hass), entry.entry_id
        )
        for domain, identifier in device.identifiers
        if domain == DOMAIN
    ]


def expected_camera(hass: HomeAssistant, entry: ConfigEntry) -> str | None:
    """Return the only camera that the full-local mode of the entry serves.

    None means that the first camera to register is paired. An entry that has never
    paired or forgotten a camera expects the one of its account, if there is exactly one.
    """
    if CONF_LOCAL_UDID in entry.data:
        return entry.data[CONF_LOCAL_UDID]
    udids = known_udids(hass, entry)
    return udids[0] if len(udids) == 1 else None


def _has_claim(hass: HomeAssistant, entry: ConfigEntry, udid: str) -> bool:
    """Tell whether the entry serves a camera that may not be a device yet."""
    if entry.options.get(CONF_MODE) == MODE_FULL_LOCAL and udid == entry.data.get(
        CONF_LOCAL_UDID
    ):
        return True
    data = loaded_data(entry)
    return bool(data) and udid in data.coordinator.devices


def find_owner(hass: HomeAssistant, udid: str) -> ConfigEntry | None:
    """Return the entry that the camera belongs to.

    Registered devices and the order of the entries decide, so the answer is the same
    whichever entry is loaded first.
    """
    entries = hass.config_entries.async_entries(DOMAIN)
    for entry in entries:
        if udid in known_udids(hass, entry):
            return entry
    return next((entry for entry in entries if _has_claim(hass, entry, udid)), None)


def _issue_prefix(entry: ConfigEntry) -> str:
    return f"camera_taken_{entry.entry_id}_"


@callback
def async_may_serve(hass: HomeAssistant, entry: ConfigEntry, udid: str) -> bool:
    """Tell whether the entry may serve the camera; a repair issue explains a refusal."""
    issue_id = f"{_issue_prefix(entry)}{udid}"
    owner = find_owner(hass, udid)
    if owner is None or owner.entry_id == entry.entry_id:
        ir.async_delete_issue(hass, DOMAIN, issue_id)
        return True
    if ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is None:
        _LOGGER.warning(
            "The camera %s belongs to another Aiwit entry, which alone serves it. See the "
            "repairs of Home Assistant",
            udid[-8:],
        )
    ir.async_create_issue(
        hass,
        DOMAIN,
        issue_id,
        is_fixable=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key="camera_taken",
        translation_placeholders={
            "camera": udid,
            "entry": entry.title,
            "owner": owner.title,
        },
    )
    return False


def _missing_prefix(entry: ConfigEntry) -> str:
    return f"camera_not_in_account_{entry.entry_id}_"


@callback
def async_check_account(
    hass: HomeAssistant, entry: ConfigEntry, account_udids: list[str]
) -> None:
    """Report the registered cameras that the account of the entry does not have."""
    is_local = entry.options.get(CONF_MODE) == MODE_FULL_LOCAL
    for udid in known_udids(hass, entry):
        if udid in account_udids or (is_local and udid == expected_camera(hass, entry)):
            async_camera_found(hass, entry, udid)
            continue
        ir.async_create_issue(
            hass,
            DOMAIN,
            f"{_missing_prefix(entry)}{udid}",
            is_fixable=False,
            severity=ir.IssueSeverity.ERROR,
            translation_key="camera_not_in_account",
            translation_placeholders={"camera": udid, "entry": entry.title},
        )


@callback
def async_camera_found(hass: HomeAssistant, entry: ConfigEntry, udid: str) -> None:
    ir.async_delete_issue(hass, DOMAIN, f"{_missing_prefix(entry)}{udid}")


@callback
def async_clear_issues(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Delete the repair issues of the entry."""
    for domain, issue_id in list(ir.async_get(hass).issues):
        if domain == DOMAIN and entry.entry_id in issue_id:
            ir.async_delete_issue(hass, DOMAIN, issue_id)


@callback
def async_remove_camera(hass: HomeAssistant, entry: ConfigEntry, udid: str) -> None:
    """Remove the camera from the entry; a device shared with another entry stays there."""
    registry = dr.async_get(hass)
    shared = {
        device.id
        for other in hass.config_entries.async_entries()
        if other.entry_id != entry.entry_id
        for device in dr.async_entries_for_config_entry(registry, other.entry_id)
    }
    for device in dr.async_entries_for_config_entry(registry, entry.entry_id):
        if (DOMAIN, udid) not in device.identifiers:
            continue
        if device.id in shared:
            registry.async_update_device(
                device.id, remove_config_entry_id=entry.entry_id
            )
        else:
            registry.async_remove_device(device.id)


@callback
def async_forget_camera(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Remove the paired camera from the entry unless its account has the camera too."""
    uid = expected_camera(hass, entry)
    if uid is None:
        return
    data = loaded_data(entry)
    client = data.client if data else None
    is_paired = uid == entry.data.get(CONF_LOCAL_UDID)
    if client and (not is_paired or uid in client.known_devices):
        return
    async_remove_camera(hass, entry, uid)

"""Which camera belongs to which config entry."""

from __future__ import annotations

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr, issue_registry as ir

from .const import CONF_LOCAL_UDID, CONF_MODE, DOMAIN, MODE_FULL_LOCAL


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
    loaded = hass.data.get(DOMAIN, {}).get(entry.entry_id)
    return bool(loaded) and udid in loaded["coordinator"].devices


def _find_owner(hass: HomeAssistant, udid: str) -> ConfigEntry | None:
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
    owner = _find_owner(hass, udid)
    if owner is None or owner.entry_id == entry.entry_id:
        ir.async_delete_issue(hass, DOMAIN, issue_id)
        return True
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
    """Delete the repair issues about the cameras of the entry."""
    prefix = (_issue_prefix(entry), _missing_prefix(entry))
    for domain, issue_id in list(ir.async_get(hass).issues):
        if domain == DOMAIN and issue_id.startswith(prefix):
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

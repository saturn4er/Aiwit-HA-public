"""Diagnostics of a config entry, without anything that identifies the user."""

from __future__ import annotations

from dataclasses import asdict
from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import HomeAssistant

from .const import CONF_LOCAL_UDID, CONF_LOGIN_SIGN_KEY, CONF_SOCKET_KEY, CONF_UDID
from .coordinator import AiwitConfigEntry

TO_REDACT = {
    CONF_USERNAME,
    CONF_PASSWORD,
    CONF_LOGIN_SIGN_KEY,
    CONF_SOCKET_KEY,
    CONF_UDID,
    CONF_LOCAL_UDID,
    "pk",
    "mac",
    "ssid",
    "image_path",
    "image_clip",
}


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: AiwitConfigEntry
) -> dict[str, Any]:
    """Return the settings and the state of the cameras."""
    # An entry whose setup has failed may run nothing.
    data = getattr(entry, "runtime_data", None)
    cameras = []
    for dev in data.coordinator.devices.values() if data else ():
        camera = asdict(dev)
        camera["has_picture"] = camera.pop("image_bytes") is not None
        cameras.append(camera)
    return async_redact_data(
        {
            "data": dict(entry.data),
            "options": dict(entry.options),
            "is_running": data is not None,
            "has_account": bool(data and data.client),
            "cameras": cameras,
            "local": data.local.diagnostics if data and data.local else None,
        },
        TO_REDACT,
    )

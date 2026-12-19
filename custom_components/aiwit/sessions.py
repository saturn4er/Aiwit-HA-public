"""Hand a cloud session from a checked login, or from before a reload, to an entry."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from homeassistant.const import CONF_USERNAME
from homeassistant.core import HomeAssistant, callback
from homeassistant.util.hass_dict import HassKey

from .const import CONF_UDID, DOMAIN

_SESSIONS: HassKey[dict[tuple[str, str], str]] = HassKey(f"{DOMAIN}_sessions")


def _key(data: Mapping[str, Any]) -> tuple[str, str]:
    return data[CONF_USERNAME], data.get(CONF_UDID, "")


@callback
def async_keep_session(
    hass: HomeAssistant,
    data: Mapping[str, Any],
    session_id: str | None,
    *,
    replace: bool = True,
) -> None:
    """Keep the session of a login with the credentials in data."""
    sessions = hass.data.setdefault(_SESSIONS, {})
    if session_id and (replace or _key(data) not in sessions):
        sessions[_key(data)] = session_id


@callback
def async_take_session(hass: HomeAssistant, data: Mapping[str, Any]) -> str | None:
    """Return the session kept for the credentials in data, once."""
    return hass.data.get(_SESSIONS, {}).pop(_key(data), None)

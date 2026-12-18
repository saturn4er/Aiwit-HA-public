"""Aiwit / EKEN Doorbell integration for Home Assistant."""

from __future__ import annotations

import asyncio
from functools import partial
import logging
from pathlib import Path
from typing import Any

import voluptuous as vol
from homeassistant.components import persistent_notification
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    CONF_PASSWORD,
    CONF_USERNAME,
    EVENT_HOMEASSISTANT_STOP,
    Platform,
)
from homeassistant.core import Event, HomeAssistant, ServiceCall, callback
from homeassistant.exceptions import (
    ConfigEntryAuthFailed,
    ConfigEntryNotReady,
    HomeAssistantError,
)
from homeassistant.helpers import config_validation as cv, entity_registry as er

from .client import AiwitClient
from .clip_archive import (
    _download_and_convert,
    _event_datetime,
    _find_event_clip,
)
from .const import (
    CONF_ADVERTISE_IP,
    CONF_CAMERA_HOST,
    CONF_DNS_SERVER,
    CONF_LOCAL_UDID,
    CONF_LOGIN_SIGN_KEY,
    CONF_MAX_WATCH_MINUTES,
    CONF_MODE,
    CONF_PK,
    CONF_RTSP_LAN,
    CONF_RTSP_PORT,
    CONF_SOCKET_KEY,
    CONF_THUMBNAIL_PATH,
    CONF_UDID,
    CONF_UPSTREAM_DNS,
    DEFAULT_MAX_WATCH_MINUTES,
    DOMAIN,
    MODE_FULL_LOCAL,
)
from .coordinator import AiwitCoordinator
from .local.control import ServerConfig
from .local.manager import LocalServer
from .pairing import async_clear_issues, async_may_serve, expected_camera

_LOGGER = logging.getLogger(__name__)

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

LOCAL_PLATFORMS: list[Platform] = [
    Platform.BINARY_SENSOR,
    Platform.SENSOR,
    Platform.CAMERA,
    Platform.NUMBER,
]
CLOUD_PLATFORMS: list[Platform] = [
    Platform.BUTTON,
    Platform.SELECT,
    Platform.SWITCH,
    Platform.IMAGE,
]
PLATFORMS: list[Platform] = [*LOCAL_PLATFORMS, *CLOUD_PLATFORMS]

SERVICE_ARCHIVE = "archive_event_clip"

ARCHIVE_SCHEMA = vol.Schema(
    {
        vol.Optional("device_udid"): cv.string,
        vol.Required("event_type"): vol.In(["ring", "pir"]),
        vol.Required("event_timestamp"): cv.string,
        vol.Required("output_root"): cv.string,
        vol.Optional("require_mount"): cv.string,
        vol.Optional("delay", default=20): vol.All(vol.Coerce(float), vol.Range(min=0, max=120)),
        vol.Optional("retries", default=8): vol.All(vol.Coerce(int), vol.Range(min=1, max=20)),
        vol.Optional("retry_delay", default=15): vol.All(
            vol.Coerce(float), vol.Range(min=1, max=120)
        ),
    }
)


def _find_client(hass: HomeAssistant, device_udid: str | None) -> tuple[AiwitClient, str]:
    entries = hass.data.get(DOMAIN, {})
    matches: list[tuple[AiwitClient, str]] = []
    local_udids: list[str | None] = []
    for data in entries.values():
        client: AiwitClient | None = data["client"]
        if client is None:
            local_udids.append(data["coordinator"].local_udid)
            continue
        for known_udid in client.known_devices:
            if device_udid is None or known_udid == device_udid:
                matches.append((client, known_udid))

    only_local = len(local_udids) == len(entries) > 0
    if not matches and (only_local or (device_udid and device_udid in local_udids)):
        raise HomeAssistantError(
            "Clips cannot be archived: the camera is in full-local mode without an "
            "Aiwit account and has no cloud clips"
        )
    if device_udid:
        if not matches:
            raise HomeAssistantError(f"Aiwit device {device_udid} is not known")
        return matches[0]
    if len(matches) != 1:
        raise HomeAssistantError(
            "device_udid is required when the configured Aiwit accounts expose "
            "zero or more than one device"
        )
    return matches[0]


async def _wait_for_mount(
    path: str, retries: int, retry_delay: float
) -> None:
    """Wait until path exists as a directory (USB/media mount ready).

    Accepts a normal directory or a mount point. Used so archive does not
    fail when the external disk is still coming online after a reboot.
    """
    mount = Path(path)
    for attempt in range(max(1, retries)):
        try:
            if mount.is_dir():
                _LOGGER.debug(
                    "Aiwit: require_mount %s available (attempt %d)", path, attempt + 1
                )
                return
        except OSError as err:
            _LOGGER.debug("Aiwit: require_mount check %s: %s", path, err)
        if attempt + 1 < retries:
            _LOGGER.debug(
                "Aiwit: waiting for mount %s (%d/%d)", path, attempt + 1, retries
            )
            await asyncio.sleep(retry_delay)
    raise HomeAssistantError(
        f"Aiwit: mount path {path} not available after {retries} attempts"
    )


async def _async_archive(hass: HomeAssistant, call: ServiceCall) -> None:
    """Archive one event's clip for as long as its entry is loaded."""
    client, device_udid = _find_client(hass, call.data.get("device_udid"))
    coordinator: AiwitCoordinator = next(
        data["coordinator"]
        for data in hass.data[DOMAIN].values()
        if data["client"] is client
    )
    await coordinator.async_run(_async_archive_clip(hass, client, device_udid, call))


async def _async_archive_clip(
    hass: HomeAssistant, client: AiwitClient, device_udid: str, call: ServiceCall
) -> None:
    """Archive one event's clip.

    Les attentes (delay + retry_delay) se font avec asyncio.sleep : aucun
    thread de l'executor HA n'est bloque pendant que le cloud publie le clip
    (avant : 1 a 3 min de thread bloque par evenement).

    Optional require_mount: wait until that path is a directory before writing
    (typical use: /media/your_storage so USB is mounted after reboot).
    """
    event_type = call.data["event_type"]
    event_ts = call.data["event_timestamp"]
    retries = call.data["retries"]
    retry_delay = call.data["retry_delay"]
    output_root = Path(call.data["output_root"])
    require_mount = call.data.get("require_mount")

    try:
        if require_mount:
            await _wait_for_mount(require_mount, retries, retry_delay)

        event_dt = _event_datetime(event_ts)
        await asyncio.sleep(call.data["delay"])
        last_error: Exception | None = None
        for attempt in range(retries):
            try:
                clip = await hass.async_add_executor_job(
                    _find_event_clip, client, device_udid, event_dt, event_type
                )
                if clip:
                    path = await hass.async_add_executor_job(
                        _download_and_convert, client, clip, output_root, 15
                    )
                    _LOGGER.info("Aiwit: archived %s -> %s", device_udid, path)
                    return
                _LOGGER.debug(
                    "Aiwit: clip %s/%s pas encore publie (essai %d/%d)",
                    device_udid, event_type, attempt + 1, retries,
                )
            except Exception as err:  # noqa: BLE001
                last_error = err
                _LOGGER.debug("Aiwit: archive essai %d/%d: %s", attempt + 1, retries, err)
            if attempt + 1 < retries:
                await asyncio.sleep(retry_delay)
        if last_error:
            raise last_error
        _LOGGER.warning(
            "Aiwit: aucun clip cloud pour l'event %s/%s a %s apres %d essais",
            device_udid, event_type, event_ts, retries,
        )
    except Exception:  # noqa: BLE001
        _LOGGER.exception(
            "Aiwit: archive_event_clip failed for %s event=%s at %s",
            device_udid, event_type, event_ts,
        )


async def async_setup(hass: HomeAssistant, config: dict[str, Any]) -> bool:
    """Set up global Aiwit services."""
    hass.services.async_register(
        DOMAIN, SERVICE_ARCHIVE, partial(_async_archive, hass), schema=ARCHIVE_SCHEMA
    )
    return True


async def _async_start_local(
    hass: HomeAssistant, entry: ConfigEntry, coordinator: AiwitCoordinator
) -> LocalServer:
    """Start the full-local servers for the paired camera, or for the first one to come."""
    expected_uid = expected_camera(hass, entry)
    if expected_uid and not async_may_serve(hass, entry, expected_uid):
        raise ConfigEntryNotReady(
            f"The camera {expected_uid} belongs to another Aiwit entry"
        )

    @callback
    def _store_camera(uid: str) -> None:
        hass.config_entries.async_update_entry(
            entry, data={**entry.data, CONF_LOCAL_UDID: uid}
        )
        if expected_uid is None:
            persistent_notification.async_create(
                hass,
                f"The camera `{uid}` is paired with the full-local mode. Every other "
                "camera is refused. If this is not your camera, open the options of the "
                "integration and forget the paired camera.",
                title="Aiwit: camera paired",
                notification_id=f"{DOMAIN}_paired_{entry.entry_id}",
            )

    local = LocalServer(
        hass,
        coordinator,
        owner=entry.entry_id,
        config=ServerConfig(
            advertise_ip=entry.options[CONF_ADVERTISE_IP],
            pk=entry.options[CONF_PK],
        ),
        camera_host=entry.options[CONF_CAMERA_HOST],
        upstream_dns=entry.options[CONF_UPSTREAM_DNS],
        rtsp_port=entry.options[CONF_RTSP_PORT],
        rtsp_lan=entry.options.get(CONF_RTSP_LAN, False),
        max_watch_minutes=entry.options.get(
            CONF_MAX_WATCH_MINUTES, DEFAULT_MAX_WATCH_MINUTES
        ),
        dns_server=entry.options.get(CONF_DNS_SERVER, True),
        expected_uid=expected_uid,
        on_pair=None if entry.data.get(CONF_LOCAL_UDID) else _store_camera,
        can_pair=partial(async_may_serve, hass, entry),
    )
    if expected_uid:
        coordinator.async_set_local_udid(expected_uid)
    await local.async_start()

    async def _stop(_event: Event) -> None:
        await local.async_stop()

    entry.async_on_unload(
        hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, _stop)
    )
    return local


def _platforms(client: AiwitClient | None) -> list[Platform]:
    return PLATFORMS if client else LOCAL_PLATFORMS


@callback
def _async_remove_cloud_entities(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Remove the entities of the platforms that need the vendor cloud."""
    registry = er.async_get(hass)
    for entity in er.async_entries_for_config_entry(registry, entry.entry_id):
        if entity.domain in CLOUD_PLATFORMS:
            registry.async_remove(entity.entity_id)


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up Aiwit from a config entry."""
    # Options take precedence; empty = default www/aiwit
    thumbnail_path = entry.options.get(CONF_THUMBNAIL_PATH) or entry.data.get(
        CONF_THUMBNAIL_PATH
    )

    login_sign_key = entry.data.get(CONF_LOGIN_SIGN_KEY, "")
    socket_key = entry.data.get(CONF_SOCKET_KEY, "")
    full_local = entry.options.get(CONF_MODE) == MODE_FULL_LOCAL
    has_cloud = bool(entry.data.get(CONF_USERNAME) and login_sign_key and socket_key)
    if not has_cloud and not full_local:
        # Entries created before 0.7.12 have no keys: ask for them (reauth flow)
        raise ConfigEntryAuthFailed(
            "Aiwit client keys are missing. Run tools/extract_keys.py on the "
            "official app package and enter the keys."
        )

    client = (
        AiwitClient(
            entry.data[CONF_USERNAME],
            entry.data[CONF_PASSWORD],
            udid=entry.data.get(CONF_UDID),
            login_sign_key=login_sign_key,
            socket_key=socket_key,
        )
        if has_cloud
        else None
    )
    coordinator = AiwitCoordinator(hass, client, thumbnail_path=thumbnail_path)

    local = await _async_start_local(hass, entry, coordinator) if full_local else None

    hass.data.setdefault(DOMAIN, {})
    hass.data[DOMAIN][entry.entry_id] = {
        "client": client,
        "coordinator": coordinator,
        "local": local,
    }

    if client is None:
        _async_remove_cloud_entities(hass, entry)

    try:
        await coordinator.async_start()
        await hass.config_entries.async_forward_entry_setups(entry, _platforms(client))
    except BaseException:
        if local:
            await local.async_stop()
        raise
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    unload_ok = await hass.config_entries.async_unload_platforms(
        entry, _platforms(hass.data[DOMAIN][entry.entry_id]["client"])
    )
    if unload_ok:
        data = hass.data[DOMAIN].pop(entry.entry_id)
        coordinator: AiwitCoordinator = data["coordinator"]
        if local := data["local"]:
            await local.async_stop()
        await coordinator.async_stop()
        async_clear_issues(hass, entry)
    return unload_ok


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Clean up after a removed config entry."""
    async_clear_issues(hass, entry)

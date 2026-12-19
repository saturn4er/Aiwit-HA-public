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
from homeassistant.helpers import (
    config_validation as cv,
    device_registry as dr,
    entity_registry as er,
)

from .client import AiwitClient
from .clip_archive import (
    _download_and_convert,
    _event_datetime,
    _find_event_clip,
)
from .const import (
    CAMERA_HOST,
    CONF_ADVERTISE_IP,
    CONF_DNS_SERVER,
    CONF_EVENT_PICTURES,
    CONF_LOCAL_UDID,
    CONF_LOGIN_SIGN_KEY,
    CONF_MAX_WATCH_MINUTES,
    CONF_MODE,
    CONF_MOTION_PICTURE_INTERVAL,
    CONF_PROXY_PORT_80,
    CONF_RTSP_LAN,
    CONF_RTSP_PORT,
    CONF_SOCKET_KEY,
    CONF_STORAGE_CONFIRMED,
    CONF_THUMBNAIL_PATH,
    CONF_UDID,
    CONF_UPSTREAM_DNS,
    DEFAULT_MAX_WATCH_MINUTES,
    DEFAULT_MOTION_PICTURE_INTERVAL,
    DOMAIN,
    MODE_FULL_LOCAL,
)
from .coordinator import AiwitConfigEntry, AiwitCoordinator, AiwitData
from .local.control import ServerConfig
from .local.manager import LocalServer
from .pairing import async_clear_issues, async_may_serve, expected_camera, loaded_data
from .picture_store import move_public_pictures
from .sessions import async_keep_session, async_take_session
from .texts import async_text

_LOGGER = logging.getLogger(__name__)

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

LOCAL_PLATFORMS: list[Platform] = [
    Platform.BINARY_SENSOR,
    Platform.SENSOR,
    Platform.CAMERA,
    Platform.NUMBER,
    Platform.IMAGE,
    Platform.EVENT,
    Platform.SWITCH,
    Platform.BUTTON,
]
CLOUD_PLATFORMS: list[Platform] = [Platform.SELECT]
PLATFORMS: list[Platform] = [*LOCAL_PLATFORMS, *CLOUD_PLATFORMS]

# Endings of the unique ids of entities that a mode does not have.
_NOT_LOCAL = ("_human_detection", "_refresh", "_test_image")
_NOT_CLOUD = ("_reachable",)
_REPLACED = ("_pir_sensitivity", "_motion_enable", "_pir_level", "_ring_volume")

# Settings of the camera's own picture upload, kept by entries of minor version 1.
_UPLOAD_DATA = ("upload_check",)
_UPLOAD_OPTIONS = ("upload_host", "snapshot_server")
# Full-local settings of minor version 2 that the integration knows itself.
_FIXED_OPTIONS = ("pk", "camera_host")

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
    entries = [
        data for entry in hass.config_entries.async_entries(DOMAIN)
        if (data := loaded_data(entry))
    ]
    matches: list[tuple[AiwitClient, str]] = []
    local_udids: list[str | None] = []
    for data in entries:
        client = data.client
        if client is None:
            local_udids.append(data.coordinator.local_udid)
            continue
        for known_udid in client.known_devices:
            if device_udid is None or known_udid == device_udid:
                matches.append((client, known_udid))

    only_local = len(local_udids) == len(entries) > 0
    if not matches and (only_local or (device_udid and device_udid in local_udids)):
        raise HomeAssistantError(
            translation_domain=DOMAIN, translation_key="archive_without_account"
        )
    if device_udid:
        if not matches:
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="archive_unknown_device"
            )
        return matches[0]
    if len(matches) != 1:
        raise HomeAssistantError(
            translation_domain=DOMAIN, translation_key="archive_device_required"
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
        translation_domain=DOMAIN,
        translation_key="archive_mount_missing",
        translation_placeholders={"path": path, "retries": str(retries)},
    )


async def _async_archive(hass: HomeAssistant, call: ServiceCall) -> None:
    """Archive one event's clip for as long as its entry is loaded."""
    client, device_udid = _find_client(hass, call.data.get("device_udid"))
    coordinator: AiwitCoordinator = next(
        data.coordinator
        for entry in hass.config_entries.async_entries(DOMAIN)
        if (data := loaded_data(entry)) and data.client is client
    )
    await coordinator.async_run(_async_archive_clip(hass, client, device_udid, call))


async def _async_archive_clip(
    hass: HomeAssistant, client: AiwitClient, device_udid: str, call: ServiceCall
) -> None:
    """Convert the clip of an event to MP4 once the cloud has published it.

    `require_mount` is a folder that has to exist first, for example a USB disk.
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
                    _LOGGER.info("Archived a clip as %s", path)
                    return
                _LOGGER.debug("The clip is not published yet (%d/%d)", attempt + 1, retries)
            except Exception as err:  # noqa: BLE001
                last_error = err
                _LOGGER.debug(
                    "Archiving failed (%d/%d): %s",
                    attempt + 1,
                    retries,
                    type(err).__name__,
                )
            if attempt + 1 < retries:
                await asyncio.sleep(retry_delay)
        if last_error:
            raise last_error
        _LOGGER.warning(
            "The cloud has no clip for the event %s at %s", event_type, event_ts
        )
    except Exception as err:  # noqa: BLE001
        # The message of a network error can hold the session of the account.
        detail = err if isinstance(err, HomeAssistantError) else type(err).__name__
        _LOGGER.error(
            "Cannot archive the clip of the event %s at %s: %s", event_type, event_ts, detail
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
            f"The camera {expected_uid[-8:]} belongs to another Aiwit entry"
        )

    async def _async_notify_paired(uid: str) -> None:
        options = "notification.options"
        persistent_notification.async_create(
            hass,
            await async_text(hass, "selector", f"{options}.camera_paired", camera=uid),
            title=await async_text(hass, "selector", f"{options}.camera_paired_title"),
            notification_id=f"{DOMAIN}_paired_{entry.entry_id}",
        )

    @callback
    def _store_camera(uid: str) -> None:
        hass.config_entries.async_update_entry(
            entry, data={**entry.data, CONF_LOCAL_UDID: uid}
        )
        if expected_uid is not None:
            return
        hass.async_create_task(_async_notify_paired(uid))
        if uid in coordinator.devices:
            # The camera has the entities of a camera that only the cloud serves.
            hass.config_entries.async_schedule_reload(entry.entry_id)

    local = LocalServer(
        hass,
        coordinator,
        owner=entry.entry_id,
        config=ServerConfig(
            advertise_ip=entry.options[CONF_ADVERTISE_IP],
        ),
        camera_host=CAMERA_HOST,
        upstream_dns=entry.options[CONF_UPSTREAM_DNS],
        rtsp_port=entry.options[CONF_RTSP_PORT],
        rtsp_lan=entry.options.get(CONF_RTSP_LAN, False),
        max_watch_minutes=entry.options.get(
            CONF_MAX_WATCH_MINUTES, DEFAULT_MAX_WATCH_MINUTES
        ),
        event_pictures=entry.options.get(CONF_EVENT_PICTURES, True),
        proxy_port_80=entry.options.get(CONF_PROXY_PORT_80, False),
        storage_confirmed=entry.options.get(CONF_STORAGE_CONFIRMED, False),
        motion_picture_interval=entry.options.get(
            CONF_MOTION_PICTURE_INTERVAL, DEFAULT_MOTION_PICTURE_INTERVAL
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


def _platforms(entry: ConfigEntry) -> list[Platform]:
    return (
        LOCAL_PLATFORMS if entry.options.get(CONF_MODE) == MODE_FULL_LOCAL else PLATFORMS
    )


@callback
def _async_remove_unused_entities(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Remove the entities that the mode of the entry does not have."""
    is_local = entry.options.get(CONF_MODE) == MODE_FULL_LOCAL
    unused = _REPLACED + (_NOT_LOCAL if is_local else _NOT_CLOUD)
    registry = er.async_get(hass)
    for entity in er.async_entries_for_config_entry(registry, entry.entry_id):
        if (is_local and entity.domain in CLOUD_PLATFORMS) or entity.unique_id.endswith(
            unused
        ):
            registry.async_remove(entity.entity_id)


async def async_migrate_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Drop unused settings and entities, and move the pictures to a private folder."""
    if entry.version > 1:
        return False
    if entry.minor_version < 2:
        hass.config_entries.async_update_entry(
            entry,
            data={k: v for k, v in entry.data.items() if k not in _UPLOAD_DATA},
            options={k: v for k, v in entry.options.items() if k not in _UPLOAD_OPTIONS},
            minor_version=2,
        )
    if entry.minor_version < 3:
        data, options = dict(entry.data), dict(entry.options)
        for key in _FIXED_OPTIONS:
            options.pop(key, None)
        folder = data.pop(CONF_THUMBNAIL_PATH, None)
        if not options.get(CONF_THUMBNAIL_PATH):
            options.pop(CONF_THUMBNAIL_PATH, None)
            if folder:
                options[CONF_THUMBNAIL_PATH] = folder
        if CONF_THUMBNAIL_PATH not in options:
            try:
                await hass.async_add_executor_job(move_public_pictures, hass)
            except OSError as err:
                _LOGGER.warning("Cannot move the pictures to the private folder: %s", err)
        registry = er.async_get(hass)
        for entity in er.async_entries_for_config_entry(registry, entry.entry_id):
            if entity.domain == "sensor" and entity.unique_id.endswith("_online"):
                registry.async_remove(entity.entity_id)
        hass.config_entries.async_update_entry(
            entry, data=data, options=options, minor_version=3
        )
    return True


async def async_setup_entry(hass: HomeAssistant, entry: AiwitConfigEntry) -> bool:
    """Set up Aiwit from a config entry."""
    thumbnail_path = entry.options.get(CONF_THUMBNAIL_PATH)

    login_sign_key = entry.data.get(CONF_LOGIN_SIGN_KEY, "")
    socket_key = entry.data.get(CONF_SOCKET_KEY, "")
    full_local = entry.options.get(CONF_MODE) == MODE_FULL_LOCAL
    has_cloud = bool(entry.data.get(CONF_USERNAME) and login_sign_key and socket_key)
    if not has_cloud and not full_local:
        # The reauth flow asks for the missing keys.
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
            session_id=async_take_session(hass, entry.data),
        )
        if has_cloud
        else None
    )
    coordinator = AiwitCoordinator(hass, client, thumbnail_path=thumbnail_path)

    entry.runtime_data = data = AiwitData(client, coordinator, _platforms(entry))
    _async_remove_unused_entities(hass, entry)

    try:
        if full_local:
            data.local = await _async_start_local(hass, entry, coordinator)
        await coordinator.async_start()
        await hass.config_entries.async_forward_entry_setups(entry, data.platforms)
    except BaseException:
        await _async_stop(data)
        raise
    return True


async def _async_stop(data: AiwitData) -> None:
    if data.local:
        await data.local.async_stop()
    await data.coordinator.async_stop()


async def async_unload_entry(hass: HomeAssistant, entry: AiwitConfigEntry) -> bool:
    """Unload a config entry."""
    unload_ok = await hass.config_entries.async_unload_platforms(
        entry, entry.runtime_data.platforms
    )
    if unload_ok:
        await _async_stop(entry.runtime_data)
        if client := entry.runtime_data.client:
            async_keep_session(hass, entry.data, client.session_id, replace=False)
        async_clear_issues(hass, entry)
    return unload_ok


async def async_remove_config_entry_device(
    hass: HomeAssistant, entry: ConfigEntry, device: dr.DeviceEntry
) -> bool:
    """Let the user delete a camera that the entry does not get from its account.

    Deleting the paired camera opens the pairing again.
    """
    udids = {udid for domain, udid in device.identifiers if domain == DOMAIN}
    loaded = loaded_data(entry)
    client = loaded.client if loaded else None
    if client and udids & set(client.known_devices):
        return False
    if loaded:
        for udid in udids:
            loaded.coordinator.devices.pop(udid, None)
    if entry.data.get(CONF_LOCAL_UDID) in udids:
        hass.config_entries.async_update_entry(
            entry, data={**entry.data, CONF_LOCAL_UDID: None}
        )
        hass.config_entries.async_schedule_reload(entry.entry_id)
    return True


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Clean up after a removed config entry."""
    async_clear_issues(hass, entry)

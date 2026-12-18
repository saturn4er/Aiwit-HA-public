"""Camera entity: live view of the doorbell."""

from __future__ import annotations

import asyncio
import logging

from homeassistant.components.camera import (
    Camera,
    CameraEntityFeature,
)
from homeassistant.components.ffmpeg import get_ffmpeg_manager
from homeassistant.components.stream import Stream
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .cloud_live import CloudLive
from .const import CONF_MAX_WATCH_MINUTES, DEFAULT_MAX_WATCH_MINUTES, DOMAIN
from .coordinator import AiwitCoordinator
from .live import LiveView
from .local.manager import LocalServer

_LOGGER = logging.getLogger(__name__)

JPEG_TIMEOUT = 10
RTSP_SOCKET_TIMEOUT_US = 30_000_000


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    data = hass.data[DOMAIN][entry.entry_id]
    coordinator: AiwitCoordinator = data["coordinator"]
    local: LocalServer | None = data["local"]
    max_watch_minutes = entry.options.get(
        CONF_MAX_WATCH_MINUTES, DEFAULT_MAX_WATCH_MINUTES
    )
    known: set[str] = set()

    @callback
    def _add_local_camera() -> None:
        udid = coordinator.local_udid
        if udid is None or udid in known:
            return
        known.add(udid)
        async_add_entities([AiwitCamera(coordinator, local, udid)])

    @callback
    def _add_cloud_cameras() -> None:
        new = [udid for udid in coordinator.devices if udid not in known]
        known.update(new)
        async_add_entities(
            AiwitCloudCamera(
                coordinator, CloudLive(hass, coordinator, udid, max_watch_minutes), udid
            )
            for udid in new
        )

    add_cameras = _add_local_camera if local else _add_cloud_cameras
    entry.async_on_unload(coordinator.async_add_listener(add_cameras))
    add_cameras()


class AiwitCamera(CoordinatorEntity[AiwitCoordinator], Camera):
    """Live view of the doorbell, with the last key frame as still image.

    The doorbell runs on battery and sleeps. A client that opens the RTSP stream wakes it
    and waits there until the video arrives. Still images never wake it.
    """

    _attr_has_entity_name = True
    _attr_name = "Live view"
    _attr_supported_features = CameraEntityFeature.STREAM

    def __init__(
        self, coordinator: AiwitCoordinator, live: LiveView, udid: str
    ) -> None:
        super().__init__(coordinator)
        Camera.__init__(self)
        self._live = live
        self._jpeg: bytes | None = None
        self._jpeg_keyframe: bytes | None = None
        self._jpeg_lock = asyncio.Lock()
        self._attr_unique_id = f"{udid}_camera"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, udid)},
            name=f"Aiwit {udid[-8:]}",
            manufacturer="Aiwit",
            model="Doorbell",
        )

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(
            self._live.async_add_live_listener(self.async_write_ha_state)
        )
        self._live.has_waiting_viewer = self._has_open_view

    @callback
    def _has_open_view(self) -> bool:
        """Tell whether a view is open in Home Assistant, even between two retries."""
        return bool(self.stream and self.stream.outputs())

    @property
    def available(self) -> bool:
        return True

    @property
    def is_streaming(self) -> bool:
        return self._live.hub.is_live

    async def async_create_stream(self) -> Stream | None:
        stream = await super().async_create_stream()
        if stream:
            # The default of 5 s is shorter than the time the camera takes to wake up.
            stream.pyav_options["stimeout"] = str(RTSP_SOCKET_TIMEOUT_US)
        return stream

    async def stream_source(self) -> str | None:
        return self._live.rtsp_url

    async def async_camera_image(
        self, width: int | None = None, height: int | None = None
    ) -> bytes | None:
        async with self._jpeg_lock:
            keyframe = self._live.hub.last_keyframe
            if keyframe and keyframe != self._jpeg_keyframe:
                jpeg = await self._async_to_jpeg(keyframe)
                if jpeg:
                    self._jpeg = jpeg
                    self._jpeg_keyframe = keyframe
            return self._jpeg

    async def _async_to_jpeg(self, keyframe: bytes) -> bytes | None:
        try:
            process = await asyncio.create_subprocess_exec(
                get_ffmpeg_manager(self.hass).binary,
                *("-hide_banner", "-loglevel", "error"),
                *("-f", "h264", "-i", "pipe:0"),
                *("-frames:v", "1", "-c:v", "mjpeg", "-f", "image2pipe", "pipe:1"),
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except OSError as err:
            _LOGGER.warning("Cannot run ffmpeg: %s", err)
            return None
        try:
            async with asyncio.timeout(JPEG_TIMEOUT):
                stdout, stderr = await process.communicate(keyframe)
        except TimeoutError:
            _LOGGER.debug("ffmpeg did not decode the key frame in time")
            return None
        finally:
            if process.returncode is None:
                process.kill()
                await process.wait()
        if not stdout:
            _LOGGER.debug("ffmpeg returned no image: %s", stderr.decode(errors="replace"))
        return stdout or None


class AiwitCloudCamera(AiwitCamera):
    """Live view through the vendor cloud; the entity owns the viewer session."""

    _live: CloudLive

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        await self._live.async_start()

    async def async_will_remove_from_hass(self) -> None:
        await super().async_will_remove_from_hass()
        await self._live.async_stop()

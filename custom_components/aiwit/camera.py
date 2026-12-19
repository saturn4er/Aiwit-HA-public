"""Camera entity: live view of the doorbell."""

from __future__ import annotations

import asyncio

from homeassistant.components.camera import (
    Camera,
    CameraEntityFeature,
)
from homeassistant.components.stream import Stream
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .cloud_live import CloudLive
from .const import CONF_MAX_WATCH_MINUTES, DEFAULT_MAX_WATCH_MINUTES
from .coordinator import AiwitConfigEntry, AiwitCoordinator
from .entity import AiwitEntity, async_add_per_camera
from .keyframe import async_to_jpeg
from .live import LiveView

RTSP_SOCKET_TIMEOUT_US = 30_000_000


async def async_setup_entry(
    hass: HomeAssistant,
    entry: AiwitConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    coordinator = entry.runtime_data.coordinator
    local = entry.runtime_data.local
    max_watch_minutes = entry.options.get(
        CONF_MAX_WATCH_MINUTES, DEFAULT_MAX_WATCH_MINUTES
    )

    @callback
    def _create(udid: str) -> list[AiwitCamera]:
        if local is None:
            live = CloudLive(hass, coordinator, udid, max_watch_minutes)
            return [AiwitCloudCamera(coordinator, live, udid)]
        # The full-local mode serves one camera.
        return [AiwitCamera(coordinator, local, udid)] if udid == coordinator.local_udid else []

    async_add_per_camera(entry, async_add_entities, _create)


class AiwitCamera(AiwitEntity, Camera):
    """Live view of the doorbell; its still image is the latest picture of the camera.

    The doorbell runs on battery and sleeps. A client that opens the RTSP stream wakes it
    and waits there until the video arrives. Still images never wake it.
    """

    _attr_supported_features = CameraEntityFeature.STREAM

    def __init__(
        self, coordinator: AiwitCoordinator, live: LiveView, udid: str
    ) -> None:
        super().__init__(coordinator, udid, "camera", "live_view")
        Camera.__init__(self)
        self._live = live
        self._jpeg: bytes | None = None
        self._jpeg_keyframe: bytes | None = None
        self._jpeg_lock = asyncio.Lock()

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
            if self._live.preview and self._live.preview[1] is keyframe:
                return self._live.preview[0]
            if keyframe and keyframe != self._jpeg_keyframe:
                jpeg = await async_to_jpeg(self.hass, keyframe)
                if jpeg:
                    self._jpeg = jpeg
                    self._jpeg_keyframe = keyframe
            return self._jpeg


class AiwitCloudCamera(AiwitCamera):
    """Live view through the vendor cloud; the entity owns the viewer session."""

    _live: CloudLive

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        await self._live.async_start()

    async def async_will_remove_from_hass(self) -> None:
        await super().async_will_remove_from_hass()
        await self._live.async_stop()

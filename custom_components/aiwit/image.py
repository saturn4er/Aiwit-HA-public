"""Image entity: the picture of the latest ring or motion that has one.

In the cloud mode it is the thumbnail of the clip. In the full-local mode it is a picture
that the camera sent to Home Assistant, and the state is the time of the event.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from homeassistant.components.image import ImageEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .coordinator import AiwitConfigEntry, AiwitCoordinator
from .entity import AiwitEntity, async_add_per_camera


async def async_setup_entry(
    hass: HomeAssistant,
    entry: AiwitConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    coordinator = entry.runtime_data.coordinator
    async_add_per_camera(
        entry,
        async_add_entities,
        lambda udid: [AiwitLastEventImage(hass, coordinator, udid)],
    )


class AiwitLastEventImage(AiwitEntity, ImageEntity):
    """The latest picture of an event; a restart keeps it."""

    def __init__(
        self, hass: HomeAssistant, coordinator: AiwitCoordinator, udid: str
    ) -> None:
        super().__init__(coordinator, udid, "last_event_image")
        ImageEntity.__init__(self, hass)

    @property
    def image_last_updated(self) -> datetime | None:
        return self._dev.image_updated

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        dev = self._dev
        if dev.image_event is None:
            return None
        return {
            "event_type": dev.image_event,
            "event_time": dev.image_event_time,
            "picture_taken": dev.image_taken,
        }

    async def async_image(self) -> bytes | None:
        return self._dev.image_bytes

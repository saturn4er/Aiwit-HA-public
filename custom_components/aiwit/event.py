"""Event entities: rings and motion."""

from __future__ import annotations

from homeassistant.components.event import (
    EventDeviceClass,
    EventEntity,
    EventEntityDescription,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .coordinator import AiwitConfigEntry, AiwitCoordinator
from .entity import AiwitEntity, async_add_per_camera

# The name that `aiwit_event` has for each kind of event, and its entity.
EVENTS = {
    "ring": EventEntityDescription(
        key="doorbell", device_class=EventDeviceClass.DOORBELL, event_types=["ring"]
    ),
    "pir": EventEntityDescription(
        key="motion_event", device_class=EventDeviceClass.MOTION, event_types=["motion"]
    ),
}


async def async_setup_entry(
    hass: HomeAssistant,
    entry: AiwitConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    coordinator = entry.runtime_data.coordinator
    async_add_per_camera(
        entry,
        async_add_entities,
        lambda udid: [AiwitEvent(coordinator, udid, kind) for kind in EVENTS],
    )


class AiwitEvent(AiwitEntity, EventEntity):
    """Fires once for every ring or motion."""

    def __init__(self, coordinator: AiwitCoordinator, udid: str, kind: str) -> None:
        self.entity_description = EVENTS[kind]
        super().__init__(coordinator, udid, self.entity_description.key)
        self._kind = kind

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(
            self.coordinator.async_listen_events(self._udid, self._kind, self._fire)
        )

    @callback
    def _fire(self) -> None:
        self._trigger_event(self.event_types[0])
        self.async_write_ha_state()

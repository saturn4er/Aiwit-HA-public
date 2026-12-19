"""What every Aiwit entity has in common."""

from __future__ import annotations

from collections.abc import Callable, Iterable

from homeassistant.core import callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity import Entity
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN, MANUFACTURER, device_name
from .coordinator import AiwitConfigEntry, AiwitCoordinator, DeviceData


@callback
def async_add_per_camera(
    entry: AiwitConfigEntry,
    async_add_entities: AddEntitiesCallback,
    create: Callable[[str], Iterable[Entity]],
) -> None:
    """Add the entities of every camera as soon as the camera is known."""
    coordinator = entry.runtime_data.coordinator
    known: set[str] = set()

    @callback
    def _add() -> None:
        new = [udid for udid in coordinator.devices if udid not in known]
        known.update(new)
        if entities := [entity for udid in new for entity in create(udid)]:
            async_add_entities(entities)

    entry.async_on_unload(coordinator.async_add_listener(_add))
    _add()


class AiwitEntity(CoordinatorEntity[AiwitCoordinator]):
    """An entity of one camera.

    The key names the entity in the translations and in its unique id. The coordinator
    keeps the details of the device up to date.
    """

    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: AiwitCoordinator,
        udid: str,
        key: str,
        translation_key: str | None = None,
    ) -> None:
        super().__init__(coordinator)
        self._udid = udid
        self._attr_translation_key = translation_key or key
        self._attr_unique_id = f"{udid}_{key}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, udid)},
            name=device_name(udid),
            manufacturer=MANUFACTURER,
        )

    @property
    def _dev(self) -> DeviceData:
        return self.coordinator.devices.get(self._udid) or DeviceData(self._udid)

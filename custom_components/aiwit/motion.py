"""What the two settings of the motion detection have in common."""

from __future__ import annotations

from functools import partial
from typing import Any

from .coordinator import AiwitCoordinator
from .entity import AiwitEntity
from .local.manager import LocalServer


class AiwitMotionEntity(AiwitEntity):
    """A setting that is part of the motion level: 0 is off, 1 (fast) to 25 (slow) is on."""

    def __init__(
        self,
        coordinator: AiwitCoordinator,
        udid: str,
        key: str,
        local: LocalServer | None,
    ) -> None:
        super().__init__(coordinator, udid, key)
        self._local = local

    @property
    def _pending(self) -> int | None:
        return self._local.pending_motion_level if self._local else None

    @property
    def _wanted_level(self) -> int | None:
        """The level that waits for the camera, or else the one that it has."""
        return self._dev.pir_level if self._pending is None else self._pending

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        attributes = {
            "confirmed_level": self._dev.pir_level,
            # The bare report: the camera says 3 also for the levels below.
            "reported_level": self._dev.pir_reported,
        }
        if self._local:
            attributes["pending"] = self._pending is not None
            attributes["pending_level"] = self._pending
        return attributes

    async def _async_set_level(self, level: int) -> None:
        try:
            if self._local:
                await self._local.async_set_motion_level(level)
            else:
                await self.coordinator.async_change_property(
                    self._udid,
                    "PIR",
                    level << 8,
                    partial(
                        self.hass.async_add_executor_job,
                        self.coordinator.client.set_motion_level,
                        self._udid,
                        level,
                    ),
                )
        finally:
            self.coordinator.async_update_listeners()

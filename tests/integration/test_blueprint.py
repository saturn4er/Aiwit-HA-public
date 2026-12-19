"""The automation blueprint, run by Home Assistant's own automation component."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

from homeassistant.components.automation.config import AUTOMATION_BLUEPRINT_SCHEMA
from homeassistant.components.blueprint import models
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util, yaml as yaml_util
import pytest
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
    async_mock_service,
)

PATH = Path(__file__).parents[2] / "blueprints/automation/aiwit/doorbell_notification.yaml"
RING, MOTION = "event.door_doorbell", "event.door_motion"
IMAGE, CAMERA = "image.door_last_event_image", "camera.door"


def load() -> models.Blueprint:
    return models.Blueprint(
        yaml_util.load_yaml_dict(PATH),
        expected_domain="automation",
        path="aiwit/doorbell_notification.yaml",
        schema=AUTOMATION_BLUEPRINT_SCHEMA,
    )


class Door:
    def __init__(self, hass, freezer) -> None:
        self.hass = hass
        self.freezer = freezer
        self.phones = [
            async_mock_service(hass, "notify", f"mobile_app_{name}")
            for name in ("ann_s_iphone", "pixel")
        ]

    async def fire(self, entity: str = RING) -> None:
        self.hass.states.async_set(entity, dt_util.utcnow().isoformat())
        await self.settle()

    async def picture(self, age: int = 0) -> None:
        taken = dt_util.utcnow() - timedelta(seconds=age)
        self.hass.states.async_set(IMAGE, taken.isoformat(), {"event_time": taken})
        await self.settle()

    async def wait(self, seconds: int) -> None:
        self.freezer.tick(seconds)
        async_fire_time_changed(self.hass)
        await self.settle()

    async def settle(self) -> None:
        """Let the automation run up to its next wait."""
        for _ in range(100):
            await asyncio.sleep(0)

    @property
    def sent(self) -> list[dict]:
        assert len(self.phones[0]) == len(self.phones[1])
        return [call.data for call in self.phones[0]]


async def start(hass, inputs: dict) -> None:
    config = {
        "use_blueprint": {
            "path": "aiwit/doorbell_notification.yaml",
            "input": {
                "doorbell_event": RING,
                "image_entity": IMAGE,
                "camera_entity": CAMERA,
                **inputs,
            },
        }
    }
    with patch.object(models.DomainBlueprints, "_load_blueprint", return_value=load()):
        assert await async_setup_component(hass, "automation", {"automation": config})


@pytest.fixture
def inputs() -> dict:
    return {}


@pytest.fixture
async def door(hass, freezer, inputs) -> Door:
    entry = MockConfigEntry(domain="mobile_app")
    entry.add_to_hass(hass)
    devices = [
        dr.async_get(hass).async_get_or_create(
            config_entry_id=entry.entry_id,
            identifiers={("mobile_app", name)},
            manufacturer=manufacturer,
            name=name,
        ).id
        for name, manufacturer in (("Ann's iPhone", "Apple"), ("Pixel", "Google"))
    ]
    hass.states.async_set(RING, "unknown")
    hass.states.async_set(MOTION, "unknown")
    door = Door(hass, freezer)
    await door.picture(age=300)
    await start(hass, {"notify_devices": devices, **inputs})
    await door.settle()
    assert hass.states.async_entity_ids("automation")
    return door


def test_blueprint_is_valid() -> None:
    assert load().validate() is None


@pytest.mark.parametrize("inputs", [{"notify_at_once": False}])
async def test_ring_waits_for_its_picture(door) -> None:
    await door.fire()
    await door.wait(20)
    assert door.sent == []
    await door.picture(age=20)
    (message,) = door.sent
    assert (message["title"], message["message"]) == ("Doorbell", "Someone is at the door.")
    data = message["data"]
    assert data["image"] == f"/api/image_proxy/{IMAGE}"
    assert data["url"] == data["clickAction"] == f"/?more-info-entity-id={CAMERA}"
    assert "push" not in data
    uris = [phone[0].data["data"]["actions"][0]["uri"] for phone in door.phones]
    assert uris == [f"/?more-info-entity-id={CAMERA}", f"entityId:{CAMERA}"]


@pytest.mark.parametrize("inputs", [{"notify_at_once": False}])
async def test_ring_without_a_picture_is_sent_after_the_wait(door) -> None:
    await door.fire()
    await door.wait(36)
    (message,) = door.sent
    assert "image" not in message["data"]


@pytest.mark.parametrize("inputs", [{"picture_timeout": 0}])
async def test_no_wait_sends_once_without_a_picture(door) -> None:
    await door.fire()
    await door.picture()
    (message,) = door.sent
    assert "image" not in message["data"]


@pytest.mark.parametrize("inputs", [{"critical": True}])
async def test_picture_replaces_the_first_notification_silently(door) -> None:
    await door.fire()
    assert len(door.sent) == 1
    await door.picture()
    first, second = (message["data"] for message in door.sent)
    assert first["push"]["sound"] == {"name": "default", "critical": 1, "volume": 1.0}
    assert "image" not in first
    assert second["push"] == {"sound": "none"}
    assert second["image"] and second["tag"] == first["tag"]
    await door.wait(60)
    await door.fire()
    await door.wait(36)
    assert len(door.sent) == 3


@pytest.mark.parametrize(
    "inputs", [{"motion_event": [MOTION], "critical": True, "picture_timeout": 0, "cooldown": 60}]
)
async def test_motion_and_cooldown(door) -> None:
    await door.fire(MOTION)
    assert door.sent[0]["title"] == "Motion"
    assert "push" not in door.sent[0]["data"]
    await door.wait(10)
    await door.fire()
    assert [message["title"] for message in door.sent] == ["Motion", "Doorbell"]
    await door.wait(10)
    await door.fire()
    await door.fire(MOTION)
    assert len(door.sent) == 2
    await door.wait(61)
    await door.fire(MOTION)
    await door.fire()
    assert len(door.sent) == 4


@pytest.mark.parametrize("inputs", [{"picture_timeout": 0}])
async def test_restored_event_is_not_sent(hass, door) -> None:
    old = (dt_util.utcnow() - timedelta(hours=1)).isoformat()
    hass.states.async_set(RING, "unavailable")
    hass.states.async_set(RING, old)
    hass.states.async_set(RING, "unavailable")
    await door.settle()
    await door.fire(MOTION)
    assert door.sent == []
    hass.states.async_remove(RING)
    await door.fire()
    assert door.sent == []


@pytest.mark.parametrize("inputs", [{"picture_timeout": 0}])
async def test_a_deleted_phone_does_not_stop_the_others(hass, door) -> None:
    registry = dr.async_get(hass)
    (entry,) = hass.config_entries.async_entries("mobile_app")
    iphone = next(
        device
        for device in dr.async_entries_for_config_entry(registry, entry.entry_id)
        if device.name == "Ann's iPhone"
    )
    registry.async_remove_device(iphone.id)
    await door.fire()
    assert [len(phone) for phone in door.phones] == [0, 1]


@pytest.mark.parametrize("error", [None, HomeAssistantError("no connection")])
async def test_a_failing_phone_does_not_stop_the_others(hass, door, error) -> None:
    """The action of the first phone is missing, or fails."""
    if error:
        async_mock_service(hass, "notify", "mobile_app_ann_s_iphone", raise_exception=error)
    else:
        hass.services.async_remove("notify", "mobile_app_ann_s_iphone")
    await door.fire()
    assert len(door.phones[1]) == 1
    await door.picture()
    first, second = (call.data["data"] for call in door.phones[1])
    assert "image" not in first
    assert second["image"]


async def test_ten_phones_get_the_ring(hass, freezer) -> None:
    entry = MockConfigEntry(domain="mobile_app")
    entry.add_to_hass(hass)
    phones = [
        dr.async_get(hass).async_get_or_create(
            config_entry_id=entry.entry_id, identifiers={("mobile_app", name)}, name=name
        )
        for name in (f"Phone {number}" for number in range(10))
    ]
    calls = [async_mock_service(hass, "notify", f"mobile_app_phone_{n}") for n in range(10)]
    hass.states.async_set(RING, "unknown")
    door = Door(hass, freezer)
    await start(hass, {"notify_devices": [phone.id for phone in phones]})
    await door.fire()
    await door.picture()
    assert [len(phone) for phone in calls] == [2] * 10

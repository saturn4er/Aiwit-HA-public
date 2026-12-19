"""Motion detection, its reaction delay and the SD card."""

from __future__ import annotations

import asyncio
from unittest.mock import patch

from conftest import ENTRY_DATA, LOCAL_OPTIONS, UID, make_entry, setup
import fakes
from homeassistant.core import State
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
import pytest
from pytest_homeassistant_custom_component.common import (
    async_get_persistent_notifications,
    mock_restore_cache_with_extra_data,
)
from test_entities import entity_id
from test_full_local import settle, state
from test_ring_volume import short_timeout, until  # noqa: F401

from custom_components.aiwit.const import DOMAIN

DELAY = ("number", "motion_delay")
DETECTION = ("switch", "motion_detection")
PAIRED = {**ENTRY_DATA, "local_udid": UID}


def call(hass, platform: str, key: str, service: str, **data) -> asyncio.Task:
    target = {"entity_id": entity_id(hass, platform, key), **data}
    return asyncio.create_task(
        hass.services.async_call(platform, service, target, blocking=True)
    )


def set_delay(hass, value: int) -> asyncio.Task:
    return call(hass, *DELAY, "set_value", value=value)


def turn(hass, on: bool) -> asyncio.Task:
    return call(hass, *DETECTION, "turn_on" if on else "turn_off")


def shown(hass) -> tuple[str | None, str | None]:
    return state(hass, *DETECTION), state(hass, *DELAY)


@pytest.fixture
async def control(hass) -> fakes.ControlServer:
    await setup(hass, make_entry(LOCAL_OPTIONS, data=PAIRED))
    control = fakes.ControlServer.last()
    control.kwargs["on_hello"](fakes.CameraHello(UID, None))
    control.kwargs["on_properties"](UID, {"PIR": 15})
    await settle(hass)
    assert shown(hass) == ("on", "15")
    return control


def echo_local(control, level: int, ok: bool = True) -> None:
    control.kwargs["on_property_set"](UID, {"PIR": level << 8}, ok)


async def test_awake_camera_is_turned_off_and_on_again(hass, control) -> None:
    control.connected = True
    for on, level in ((False, 0), (True, 15)):
        control.properties.clear()
        change = turn(hass, on)
        await until(lambda: control.properties)
        assert control.properties == [("PIR", level << 8)]
        echo_local(control, level)
        await change
        await settle(hass)
        assert shown(hass) == ("on" if on else "off", "15")
        assert control.motion_level == level
    assert control.wakes == 0


async def test_delay_of_a_turned_off_detection_waits_for_it(hass, control) -> None:
    control.connected = True
    echo_local(control, 0)
    await set_delay(hass, 20)
    assert control.properties == []
    assert shown(hass)[1] == "20"
    change = turn(hass, True)
    await until(lambda: control.properties == [("PIR", 5120)])
    echo_local(control, 20)
    await change


async def test_sleeping_camera_gets_the_last_change(hass, control) -> None:
    await set_delay(hass, 10)
    await turn(hass, False)
    assert hass.states.get(entity_id(hass, *DETECTION)).attributes["pending_level"] == 0
    assert hass.states.get(entity_id(hass, *DELAY)).attributes["pending_level"] == 0
    await turn(hass, True)
    assert control.properties == []
    assert control.wakes == 0
    control.connected = True
    control.kwargs["on_hello"](fakes.CameraHello(UID, "PIR"))
    await until(lambda: control.properties == [("PIR", 2560)])
    echo_local(control, 10)
    await settle(hass)
    assert shown(hass) == ("on", "10")
    assert hass.states.get(entity_id(hass, *DELAY)).attributes["pending_level"] is None


async def test_failed_pending_change_names_the_level(hass, control, short_timeout) -> None:  # noqa: F811
    await set_delay(hass, 10)
    control.connected = True
    control.kwargs["on_hello"](fakes.CameraHello(UID, "PIR"))
    await until(lambda: async_get_persistent_notifications(hass))
    (notification,) = async_get_persistent_notifications(hass).values()
    assert notification["message"] == (
        "The camera did not confirm the new motion setting. Requested value: 10."
    )


@pytest.mark.parametrize(
    ("level", "reported", "expected"),
    [(1, 3, 1), (2, 3, 2), (3, 3, 3), (0, 3, 0), (0, 0, 0), (10, 3, 1), (10, 5, 5)],
)
async def test_lowest_report_stands_for_the_levels_below(
    hass, control, level, reported, expected
) -> None:
    echo_local(control, level)
    control.kwargs["on_properties"](UID, {"PIR": reported})
    assert control.motion_level == expected


async def test_settings_survive_a_restart(hass) -> None:
    registry = er.async_get(hass)
    stored = (
        (*DETECTION, "off", {"level": 0}),
        (*DELAY, "20", {
            "native_value": 20, "native_unit_of_measurement": None,
            "native_min_value": 1, "native_max_value": 25, "native_step": 1,
        }),
        ("sensor", "sd_size", "7.212", {
            "native_value": 7385, "native_unit_of_measurement": "MiB",
        }),
    )
    for platform, key, *_ in stored:
        registry.async_get_or_create(
            platform, DOMAIN, f"{UID}_{key}", suggested_object_id=key
        )
    mock_restore_cache_with_extra_data(
        hass,
        [(State(f"{platform}.{key}", value), data) for platform, key, value, data in stored],
    )
    await setup(hass, make_entry(LOCAL_OPTIONS, data=PAIRED))
    await settle(hass)
    assert fakes.ControlServer.last().motion_level == 0
    assert shown(hass) == ("off", "20")
    assert float(state(hass, "sensor", "sd_size")) == 7385


@pytest.mark.parametrize("keys", [("sd_size", "sd_free_size"), ("tf_volume", "tf_free_space")])
async def test_sd_card_keeps_its_last_known_size(hass, control, keys) -> None:
    for values in ((7385, 6658), (-1, -1), ("bad", None)):
        control.kwargs["on_properties"](UID, dict(zip(keys, values)))
        await settle(hass)
        assert float(state(hass, "sensor", "sd_size")) == pytest.approx(7.212, abs=0.0005)
        assert float(state(hass, "sensor", "sd_free")) == pytest.approx(6.502, abs=0.0005)
    size = hass.states.get(entity_id(hass, "sensor", "sd_size"))
    assert size.attributes["unit_of_measurement"] == "GiB"


@pytest.fixture
async def client(hass):
    entry = make_entry()
    await setup(hass, entry)
    client = entry.runtime_data.client
    client._sock = object()
    client.sent = []
    with patch.object(client, "_send", client.sent.append):
        client._handle_message(
            {"cmd": "device-properties", "udid": UID, "properties": {"PIR": 3}}
        )
        await settle(hass)
        client.sent.clear()
        assert shown(hass) == ("on", "1")
        yield client


async def test_cloud_stores_a_change_before_the_camera_gets_it(hass, client) -> None:
    change = set_delay(hass, 15)
    await until(lambda: client.sent)
    request = {"udid": "app-udid", "peer": UID, "properties": {"PIR": 3840}}
    assert client.sent == [{"cmd": "save-property", **request}]
    client._handle_message({"cmd": "save-property", "err_no": 0})
    assert client.sent[1:] == [{"cmd": "set-property", **request}]
    client._handle_message({"cmd": "set-property", "err_no": 0})
    await asyncio.sleep(0.05)
    assert not change.done()
    assert shown(hass) == ("on", "1")
    client._handle_message(
        {
            "cmd": "set-property",
            "err_no": 0,
            "msg_type": "notification",
            "udid": UID,
            "properties": [{"category": "PIR", "value": 3840}],
        }
    )
    await change
    await settle(hass)
    assert shown(hass) == ("on", "15")


async def test_cloud_turns_the_detection_off(hass, client) -> None:
    change = turn(hass, False)
    await until(lambda: client.sent)
    client._handle_message({"cmd": "save-property", "err_no": 0})
    client._handle_message(
        {
            "cmd": "set-property",
            "msg_type": "notification",
            "udid": UID,
            "properties": {"PIR": 0},
        }
    )
    await change
    await settle(hass)
    assert shown(hass) == ("off", "1")
    client._handle_message(
        {"cmd": "device-properties", "udid": UID, "properties": {"PIR": 3}}
    )
    await settle(hass)
    assert shown(hass) == ("on", "1")


@pytest.mark.parametrize("refused", ["save-property", "set-property"])
async def test_cloud_refusal_of_a_level(hass, client, refused) -> None:
    change = set_delay(hass, 15)
    await until(lambda: client.sent)
    if refused == "set-property":
        client._handle_message({"cmd": "save-property", "err_no": 0})
    client._handle_message({"cmd": refused, "err_no": -3})
    with pytest.raises(HomeAssistantError) as error:
        await change
    assert error.value.translation_key == "motion_sensitivity_refused"
    assert shown(hass) == ("on", "1")


async def test_cloud_reports_the_sd_card(hass, client) -> None:
    client._handle_message(
        {"cmd": "device-info", "udid": UID, "info": {"tf_volume": 7385, "tf_free_space": 6658}}
    )
    await settle(hass)
    assert float(state(hass, "sensor", "sd_free")) == pytest.approx(6.502, abs=0.0005)


@pytest.mark.parametrize("options", [None, LOCAL_OPTIONS])
async def test_replaced_entities_are_removed(hass, options) -> None:
    entry = make_entry(options, data=PAIRED)
    entry.add_to_hass(hass)
    registry = er.async_get(hass)
    old = [
        registry.async_get_or_create(platform, DOMAIN, f"{UID}_{key}", config_entry=entry)
        for platform, key in (
            ("select", "pir_sensitivity"),
            ("switch", "motion_enable"),
            ("sensor", "pir_level"),
            ("sensor", "ring_volume"),
        )
    ]
    volume = registry.async_get_or_create(
        "number", DOMAIN, f"{UID}_ring_volume_setting", config_entry=entry
    )
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert [registry.async_get(entity.entity_id) for entity in old] == [None] * 4
    assert registry.async_get(volume.entity_id)


def levels(hass) -> list[tuple[int | None, int | None]]:
    found = [hass.states.get(entity_id(hass, *entity)).attributes for entity in (DETECTION, DELAY)]
    return [(shown["confirmed_level"], shown["reported_level"]) for shown in found]


async def test_attributes_have_the_level_of_the_camera(hass, control) -> None:
    assert levels(hass) == [(15, 15)] * 2
    await set_delay(hass, 7)
    assert shown(hass) == ("on", "7")
    assert levels(hass) == [(15, 15)] * 2
    echo_local(control, 1)
    control.kwargs["on_properties"](UID, {"PIR": 3})
    await settle(hass)
    assert levels(hass) == [(1, 3)] * 2


async def test_cloud_attributes_have_the_level_of_the_camera(hass, client) -> None:
    assert levels(hass) == [(1, 3)] * 2
    assert "pending" not in hass.states.get(entity_id(hass, *DELAY)).attributes


def is_pending(hass) -> list[bool]:
    return [
        hass.states.get(entity_id(hass, *entity)).attributes["pending"]
        for entity in (DETECTION, DELAY)
    ]


@pytest.mark.parametrize("ok", [True, False])
async def test_waiting_change_is_shown_until_the_camera_answers(hass, control, ok) -> None:
    control.kwargs["on_properties"](UID, {"PIR": 0})
    await settle(hass)
    assert (shown(hass), is_pending(hass)) == (("off", "15"), [False, False])

    await turn(hass, True)
    await set_delay(hass, 7)
    assert (shown(hass), is_pending(hass)) == (("on", "7"), [True, True])
    assert control.motion_level == 0

    control.connected = True
    control.kwargs["on_hello"](fakes.CameraHello(UID, "RING", raw={"PIR": 0}))
    await until(lambda: control.properties == [("PIR", 1792)])
    # settle() would wait for the answer of the camera.
    await asyncio.sleep(0.6)
    assert (shown(hass), is_pending(hass)) == (("on", "7"), [True, True])
    assert async_get_persistent_notifications(hass) == {}

    echo_local(control, 7, ok)
    await settle(hass, 2)
    assert (shown(hass), is_pending(hass)) == (
        ("on", "7") if ok else ("off", "15"),
        [False, False],
    )
    assert len(async_get_persistent_notifications(hass)) == (0 if ok else 1)


async def test_change_that_is_taken_back_does_not_wait(hass, control) -> None:
    control.kwargs["on_properties"](UID, {"PIR": 0})
    await settle(hass)
    await turn(hass, True)
    await turn(hass, False)
    assert (shown(hass)[0], is_pending(hass)) == ("off", [False, False])
    assert async_get_persistent_notifications(hass) == {}

"""Camera entity."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from unittest.mock import patch

from conftest import ENTRY_DATA, LOCAL_OPTIONS, UID, make_entry, setup
import fakes
from homeassistant.components.camera import (
    CameraEntityFeature,
    async_get_image,
)
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util
import pytest
from pytest_homeassistant_custom_component.common import async_fire_time_changed
from test_full_local import settle

from custom_components.aiwit.const import DOMAIN

RTSP_URL = "rtsp://127.0.0.1:8654/aiwit"


@pytest.fixture
async def camera_id(hass) -> str:
    entry = make_entry(LOCAL_OPTIONS, data={**ENTRY_DATA, "local_udid": UID})
    await setup(hass, entry)
    return er.async_get(hass).async_get_entity_id("camera", DOMAIN, f"{UID}_camera")


@pytest.fixture
def hub(hass, camera_id) -> fakes.VideoHub:
    return fakes.RtspServer.last().args[0]


def encode_keyframe(color: str) -> bytes:
    import subprocess

    return subprocess.run(
        ["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i"]
        + [f"color={color}:size=64x64:duration=1:rate=1", "-frames:v", "1"]
        + ["-c:v", "libx264", "-pix_fmt", "yuv420p", "-f", "h264", "pipe:1"],
        check=True,
        capture_output=True,
    ).stdout


async def test_sleeping_camera_stays_available(hass, camera_id) -> None:
    current = hass.states.get(camera_id)
    assert current.state == "idle"
    assert current.attributes["supported_features"] == CameraEntityFeature.STREAM
    device_id = er.async_get(hass).async_get(camera_id).device_id
    assert dr.async_get(hass).async_get(device_id).identifiers == {(DOMAIN, UID)}


async def test_sound_reaches_the_hub(hass, camera_id, hub) -> None:
    fakes.MediaReceiver.last().kwargs["on_audio"]("sound")
    assert hub.sounds == ["sound"]
    assert fakes.RtspServer.last().kwargs["audio"]


async def test_streaming_follows_the_video(hass, camera_id, hub) -> None:
    on_video = fakes.MediaReceiver.last().kwargs["on_video"]
    packet = fakes.VideoPacket(b"\x65", 0, True)
    on_video(packet)
    on_video(packet)
    assert hub.pushed == [packet, packet]
    assert hass.states.get(camera_id).state == "streaming"

    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=2))
    await hass.async_block_till_done()
    assert hass.states.get(camera_id).state == "streaming"

    hub.is_live = False
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=4))
    await hass.async_block_till_done()
    assert hass.states.get(camera_id).state == "idle"


async def test_still_image_is_converted_once_and_kept(hass, camera_id, hub) -> None:
    with pytest.raises(HomeAssistantError):
        await async_get_image(hass, camera_id)

    hub.last_keyframe = await asyncio.to_thread(encode_keyframe, "red")
    first = await async_get_image(hass, camera_id)
    assert first.content.startswith(b"\xff\xd8")
    with patch("asyncio.create_subprocess_exec") as spawn:
        assert (await async_get_image(hass, camera_id)).content == first.content
    spawn.assert_not_called()

    hub.last_keyframe = await asyncio.to_thread(encode_keyframe, "blue")
    second = await async_get_image(hass, camera_id)
    assert second.content != first.content

    hub.last_keyframe = b"garbage"
    assert (await async_get_image(hass, camera_id)).content == second.content


async def test_camera_is_kept_when_the_mode_changes(hass, camera_id) -> None:
    entry = hass.config_entries.async_entries(DOMAIN)[0]
    hass.config_entries.async_update_entry(
        entry, options={**entry.options, "mode": "cloud"}
    )
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    entry.runtime_data.client.on_state(UID, {"state": 2})
    await settle(hass)
    assert hass.states.get(camera_id).state == "idle"
    assert fakes.FakeServer.running_types() == {fakes.RtspServer}


async def test_stream_waits_for_the_camera_to_wake_up(hass, camera_id) -> None:
    entity = hass.data["camera"].get_entity(camera_id)
    assert await async_setup_component(hass, "stream", {"stream": {}})
    stream = await entity.async_create_stream()
    assert stream.source == RTSP_URL
    assert stream.pyav_options["stimeout"] == "30000000"
    entity.stream = None

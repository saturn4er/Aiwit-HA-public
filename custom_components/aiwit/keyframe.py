"""Still images from the H.264 key frames of the camera."""

from __future__ import annotations

import asyncio
import logging

from homeassistant.components.ffmpeg import get_ffmpeg_manager
from homeassistant.core import HomeAssistant

_LOGGER = logging.getLogger(__name__)

JPEG_TIMEOUT = 10


async def async_to_jpeg(hass: HomeAssistant, keyframe: bytes) -> bytes | None:
    """Decode a key frame with ffmpeg; None if that fails."""
    try:
        process = await asyncio.create_subprocess_exec(
            get_ffmpeg_manager(hass).binary,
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

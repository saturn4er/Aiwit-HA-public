"""The folder that holds the pictures of events."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
import logging
from pathlib import Path
import re
import shutil
from typing import NamedTuple
import uuid

from homeassistant.core import HomeAssistant

from .const import PICTURE_FOLDER

_LOGGER = logging.getLogger(__name__)

# Pictures of events that are kept for each camera of the full-local mode.
HISTORY_SIZE = 20
# Thumbnails of cloud clips that are kept for each camera in the default folder.
THUMBNAIL_HISTORY_SIZE = 100
_HISTORY_TIME = "%Y%m%dT%H%M%SZ"
_HISTORY_NAME = re.compile(r"_(\d{8}T\d{6}Z)_(ring|pir)\.jpg")
_THUMBNAIL_NAME = re.compile(r"_\d{14}\.jpg")


class StoredPicture(NamedTuple):
    """The latest picture of a camera; `kind` is unknown for a thumbnail of the cloud."""

    jpeg: bytes
    when: datetime
    kind: str | None


def private_folder(hass: HomeAssistant) -> Path:
    """Return the default folder, which Home Assistant does not serve."""
    return Path(hass.config.path(PICTURE_FOLDER))


def move_public_pictures(hass: HomeAssistant) -> None:
    """Move the pictures out of the default public folder of minor version 2."""
    public = Path(hass.config.path("www", PICTURE_FOLDER))
    if not public.is_dir():
        return
    private = private_folder(hass)
    private.mkdir(parents=True, exist_ok=True)
    for picture in public.glob("*.jpg"):
        target = private / picture.name
        if not target.exists():
            shutil.move(picture, target)
    if not any(public.iterdir()):
        public.rmdir()


class PictureStore:
    """Writes pictures one after the other, so that the latest one stays the latest."""

    def __init__(self, hass: HomeAssistant, folder: str | None) -> None:
        self._hass = hass
        self._folder = Path(folder) if folder else private_folder(hass)
        self._is_default = not folder
        self._public = Path(hass.config.path("www"))
        self._lock = asyncio.Lock()

    async def async_save_thumbnail(
        self, udid: str, clip_name: str, jpeg: bytes
    ) -> tuple[str, str | None]:
        """Keep the thumbnail of a clip; return the path and the URL of the latest file.

        The default folder keeps the newest ones only, a folder of the user keeps all.
        """
        stem = re.sub(r"[^A-Za-z0-9._-]+", "_", Path(clip_name).stem) or "clip"
        saved = await self._async_save(udid, stem, jpeg)
        if self._is_default:
            await self._hass.async_add_executor_job(self._prune_thumbnails, udid)
        return saved

    async def async_save_event(
        self, udid: str, kind: str, when: datetime, jpeg: bytes
    ) -> tuple[str, str | None]:
        """Keep the picture of an event and drop the oldest ones of the camera."""
        stem = f"{when.astimezone(UTC):{_HISTORY_TIME}}_{kind}"
        saved = await self._async_save(udid, stem, jpeg)
        await self._hass.async_add_executor_job(self._prune, udid)
        return saved

    async def async_load_latest(self, udid: str) -> StoredPicture | None:
        return await self._hass.async_add_executor_job(self._load_latest, udid)

    async def _async_save(
        self, udid: str, stem: str, jpeg: bytes
    ) -> tuple[str, str | None]:
        async with self._lock:
            return await self._hass.async_add_executor_job(
                self._save, udid, stem, jpeg
            )

    @staticmethod
    def _prefix(udid: str) -> str:
        return re.sub(r"[^A-Za-z0-9_-]+", "_", udid[-12:])

    def _save(self, udid: str, stem: str, jpeg: bytes) -> tuple[str, str | None]:
        self._folder.mkdir(parents=True, exist_ok=True)
        latest = self._folder / f"{self._prefix(udid)}_last.jpg"
        for target in (self._folder / f"{self._prefix(udid)}_{stem}.jpg", latest):
            partial = target.with_name(f".{target.name}.{uuid.uuid4().hex}.tmp")
            try:
                partial.write_bytes(jpeg)
                partial.replace(target)
            except OSError:
                partial.unlink(missing_ok=True)
                raise
        url = None
        if latest.is_relative_to(self._public):
            url = f"/local/{latest.relative_to(self._public).as_posix()}"
        return str(latest), url

    def _history(self, udid: str) -> list[tuple[str, str, Path]]:
        """Return the time, the kind and the path of the kept events, oldest first."""
        prefix = self._prefix(udid)
        found = []
        for path in self._folder.glob(f"{prefix}_*.jpg"):
            if match := _HISTORY_NAME.fullmatch(path.name.removeprefix(prefix)):
                found.append((*match.groups(), path))
        return sorted(found)

    def _prune(self, udid: str) -> None:
        self._delete([path for *_, path in self._history(udid)[:-HISTORY_SIZE]])

    def _prune_thumbnails(self, udid: str) -> None:
        prefix = self._prefix(udid)
        found = sorted(
            path
            for path in self._folder.glob(f"{prefix}_*.jpg")
            if _THUMBNAIL_NAME.fullmatch(path.name.removeprefix(prefix))
        )
        self._delete(found[:-THUMBNAIL_HISTORY_SIZE])

    @staticmethod
    def _delete(paths: list[Path]) -> None:
        try:
            for path in paths:
                path.unlink(missing_ok=True)
        except OSError as err:
            _LOGGER.debug("Cannot delete an old picture: %s", type(err).__name__)

    def _load_latest(self, udid: str) -> StoredPicture | None:
        try:
            latest = self._folder / f"{self._prefix(udid)}_last.jpg"
            jpeg = latest.read_bytes() if latest.exists() else None
            if history := self._history(udid):
                when, kind, path = history[-1]
                picture = path.read_bytes()
                # The latest file holds a thumbnail if the cloud was used after the event.
                if jpeg in (None, picture):
                    moment = datetime.strptime(when, _HISTORY_TIME).replace(tzinfo=UTC)
                    return StoredPicture(picture, moment, kind)
            if jpeg is None:
                return None
            moment = datetime.fromtimestamp(latest.stat().st_mtime, UTC)
            return StoredPicture(jpeg, moment, None)
        except (OSError, ValueError):
            return None

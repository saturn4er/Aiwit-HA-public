"""Upload of a picture through Home Assistant's own web server."""

from __future__ import annotations

from unittest.mock import patch

from conftest import ENTRY_DATA, LOCAL_OPTIONS, UID, make_entry, setup
import pytest

from custom_components.aiwit.local import snapshot_view

FRAME = b"\xff\xc0\x00\x0b\x08\x01\x20\x01\x60\x01\x01\x11\x00"
JPEG = b"\xff\xd8" + FRAME + b"\xff\xda\x00\x08\x01\x01\x00\x00\x3f\x00data\xff\xd9"
PATH = f"/download/{UID}/20261218_030440.jpg"


@pytest.fixture
async def entry(hass):
    entry = make_entry(LOCAL_OPTIONS, data={**ENTRY_DATA, "local_udid": UID})
    await setup(hass, entry)
    return entry


async def test_upload_reaches_the_entry(hass, entry, hass_client_no_auth) -> None:
    client = await hass_client_no_auth()
    pictures = []
    accepts, _ = hass.data[snapshot_view.DATA_SNAPSHOT_SINK]
    hass.data[snapshot_view.DATA_SNAPSHOT_SINK] = (accepts, lambda *p: pictures.append(p))
    response = await client.put(PATH, data=JPEG)
    assert response.status == 200
    assert response.headers["x-oss-hash-crc64ecma"].isdigit()
    ((uid, named, jpeg),) = pictures
    assert (uid, named.hour, jpeg) == (UID, 3, JPEG)

    def _fail(*picture) -> None:
        raise ValueError

    hass.data[snapshot_view.DATA_SNAPSHOT_SINK] = (accepts, _fail)
    assert (await client.put(PATH, data=JPEG)).status == 200


@pytest.mark.parametrize(
    ("method", "path", "body", "status"),
    [
        ("GET", PATH, None, 405),
        ("PUT", PATH.replace(UID, "EKDB_other"), JPEG, 403),
        ("PUT", PATH.replace("jpg", "png"), JPEG, 404),
        ("PUT", PATH, b"<html></html>", 400),
        ("PUT", PATH, bytes(300 * 1024), 413),
    ],
)
async def test_other_requests_are_refused(
    hass, entry, hass_client_no_auth, method, path, body, status
) -> None:
    client = await hass_client_no_auth()
    assert (await client.request(method, path, data=body)).status == status


async def test_only_local_clients_are_served(hass, entry, hass_client_no_auth) -> None:
    client = await hass_client_no_auth()
    with patch.object(snapshot_view, "is_local_client", return_value=False):
        assert (await client.put(PATH, data=JPEG)).status == 403


async def test_unloaded_entry_takes_nothing(hass, entry, hass_client_no_auth) -> None:
    client = await hass_client_no_auth()
    await hass.config_entries.async_unload(entry.entry_id)
    assert (await client.put(PATH, data=JPEG)).status == 403

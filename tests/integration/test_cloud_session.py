"""One account has one cloud session: who may log in, and when."""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
import threading
from unittest.mock import Mock, patch

from conftest import ENTRY_DATA, UID, make_entry, setup
from homeassistant.exceptions import HomeAssistantError
import pytest
from test_camera_owner import missing
from test_full_local import settle, state

from custom_components.aiwit import client as client_module
from custom_components.aiwit.client import AiwitClient
from custom_components.aiwit.const import DOMAIN


class Server:
    """The vendor's REST server: only the last session that it gave out is valid."""

    def __init__(self) -> None:
        self.logins = 0
        self.gets = 0
        self.valid = "first"
        self.cameras: list[str] | None = []
        self.barrier: threading.Barrier | None = None

    def post(self, url: str, **_kwargs) -> Mock:
        if url.endswith("app_group/login"):
            self.logins += 1
            self.valid = f"session-{self.logins}"
        return self._answer({"resultCode": 0, "content": {"session_id": self.valid}})

    def get(self, url: str, **_kwargs) -> Mock:
        self.gets += 1
        if "app_group/list_v2/" in url and self.cameras is None:
            raise client_module.requests.ConnectionError
        valid = self.valid in url
        if not valid and self.barrier:
            self.barrier.wait(5)
        servers = [{"ip": "192.0.2.30", "port": 8888}]
        cameras = [{"device_sn": sn, "state": 2} for sn in self.cameras or []]
        return self._answer(
            {
                "resultCode": 0 if valid else 10006,
                "content": {"cmd_servers": servers, "list": cameras},
            }
        )

    @staticmethod
    def _answer(payload: dict) -> Mock:
        return Mock(json=Mock(return_value=payload), raise_for_status=Mock())


@pytest.fixture
def cloud() -> None:
    """Use the real client methods."""


@pytest.fixture
def server():
    server = Server()
    with (
        patch.object(client_module.requests, "post", server.post),
        patch.object(client_module.requests, "get", server.get),
    ):
        yield server


@pytest.fixture
def client(server) -> AiwitClient:
    client = AiwitClient("user", "secret", "app", login_sign_key="a", socket_key="b")
    client.session_id = "first"
    return client


def test_parallel_rejections_share_one_login(client, server) -> None:
    server.valid = "other"
    server.barrier = threading.Barrier(4)
    with ThreadPoolExecutor(4) as pool:
        answers = list(pool.map(lambda _: client.list_clips(UID, "2026-01-01"), range(4)))
    assert [answer["resultCode"] for answer in answers] == [0] * 4
    assert server.logins == 1


def test_fight_with_another_client_does_not_repeat_the_login(client, server) -> None:
    with patch.object(client_module.time, "monotonic", return_value=1000.0) as clock:
        for _ in range(5):
            server.valid = "other"
            client.list_clips(UID, "2026-01-01")
        assert server.logins == 1

        clock.return_value += client_module.RELOGIN_INTERVAL
        assert client.list_clips(UID, "2026-01-01")["resultCode"] == 0
        assert server.logins == 2


def test_reconnect_keeps_a_valid_session(client, server) -> None:
    with patch.object(client_module.socket, "create_connection", side_effect=OSError):
        for _ in range(3):
            with pytest.raises(OSError):
                client.connect_once()
        assert server.logins == 0

        server.valid = "other"
        for _ in range(3):
            with pytest.raises(OSError):
                client.connect_once()
            assert server.logins == 1


@pytest.mark.parametrize(
    "use",
    [
        lambda client: client.login(),
        lambda client: client.fetch_servers(),
        lambda client: client.list_clips(UID, "2026-01-01"),
        lambda client: client.update_properties_rest(UID, {"PIR": 1}),
        lambda client: client.connect_once(),
        lambda client: client.start_background(),
    ],
)
def test_stopped_client_never_contacts_the_cloud(client, server, use) -> None:
    client.stop()
    with (
        patch.object(client_module.socket, "create_connection") as connect,
        pytest.raises(client_module.ClientStopped),
    ):
        use(client)
    connect.assert_not_called()
    assert (server.logins, server.gets) == (0, 0)


def test_client_stopped_during_a_request_does_not_log_in(client, server) -> None:
    server.valid = "other"
    server.barrier = Mock(wait=lambda _timeout: client.stop())
    with pytest.raises(client_module.ClientStopped):
        client.list_clips(UID, "2026-01-01")
    assert server.logins == 0


@pytest.fixture
async def entry(hass):
    with patch.object(AiwitClient, "start_background"):
        entry = make_entry(data=ENTRY_DATA)
        await setup(hass, entry)
        hass.data[DOMAIN][entry.entry_id]["client"].on_state(UID, {"state": 2})
        await settle(hass)
        yield entry


async def test_unload_cancels_the_thumbnail_retries(hass, entry) -> None:
    base = "custom_components.aiwit.coordinator"
    with (
        patch(f"{base}.THUMBNAIL_FETCH_DELAY", 0),
        patch(f"{base}.THUMBNAIL_RETRY_DELAY", 0.02),
        patch.object(AiwitClient, "fetch_event_thumbnail_ex", return_value=None) as fetch,
    ):
        hass.data[DOMAIN][entry.entry_id]["client"].on_pir(UID, {})
        async with asyncio.timeout(5):
            while not fetch.call_count:
                await asyncio.sleep(0.01)
        assert await hass.config_entries.async_unload(entry.entry_id)
        calls = fetch.call_count
        await asyncio.sleep(0.2)
        assert fetch.call_count == calls


async def test_unload_gives_up_the_archive_service(hass, entry) -> None:
    client = hass.data[DOMAIN][entry.entry_id]["client"]
    client.known_devices.append(UID)
    call = asyncio.create_task(
        hass.services.async_call(
            DOMAIN,
            "archive_event_clip",
            {
                "event_type": "pir",
                "event_timestamp": "2026-01-01T10:00:00+00:00",
                "output_root": "/tmp/aiwit",
                "delay": 100,
            },
            blocking=True,
        )
    )
    await asyncio.sleep(0.05)
    assert await hass.config_entries.async_unload(entry.entry_id)
    async with asyncio.timeout(2):
        with pytest.raises(HomeAssistantError, match="unloaded"):
            await call


LOGIN = {"cmd": "login", "err_no": 0, "devices": []}


async def test_shared_camera_comes_from_the_rest_list(hass, entry, server) -> None:
    shared = "EKDB_00000000-0000-0000-0000-000000000001"
    client = hass.data[DOMAIN][entry.entry_id]["client"]
    client.session_id = "first"
    server.cameras = [UID, shared]
    await hass.async_add_executor_job(client.refresh_devices)
    with patch.object(client, "_send") as send:
        client._handle_message(LOGIN)
        client._handle_message(LOGIN)
    await settle(hass)
    wakes = [c.args[0]["peer"] for c in send.mock_calls if c.args[0]["cmd"] == "wakeup"]
    assert sorted(wakes) == sorted([UID, shared])
    assert state(hass, "sensor", "online", shared) == "online"
    assert missing(hass) == set()


async def test_failed_list_request_keeps_the_cameras(hass, entry, server) -> None:
    client = hass.data[DOMAIN][entry.entry_id]["client"]
    client.session_id = "first"
    server.cameras = None
    await hass.async_add_executor_job(client.refresh_devices)
    client._handle_message(LOGIN)
    await settle(hass)
    assert missing(hass) == set()

    server.cameras = [UID]
    await hass.async_add_executor_job(client.refresh_devices)
    server.cameras = None
    await hass.async_add_executor_job(client.refresh_devices)
    client._handle_message(LOGIN)
    await settle(hass)
    assert missing(hass) == set()

    server.cameras = []
    await hass.async_add_executor_job(client.refresh_devices)
    client._handle_message(LOGIN)
    await settle(hass)
    assert missing(hass) == {UID}


def test_periodic_list_request_never_logs_in(client, server) -> None:
    server.valid = "other"
    client.refresh_devices(renew=False)
    assert server.logins == 0

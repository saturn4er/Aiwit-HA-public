"""Fixtures for the tests that run inside Home Assistant."""

from __future__ import annotations

from collections.abc import Generator
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

import fakes
import pytest

fakes.install()

from homeassistant.core import HomeAssistant  # noqa: E402
from pytest_homeassistant_custom_component.common import MockConfigEntry  # noqa: E402

from custom_components.aiwit.const import DOMAIN  # noqa: E402
from custom_components.aiwit.local.manager import BlockedPorts  # noqa: E402

UID = "EKDB_00000000-0000-0000-0000-000000000000"
HA_IP = "192.0.2.10"

ENTRY_DATA = {
    "username": "user@example.com",
    "password": "secret",
    "login_sign_key": "sign-key",
    "socket_key": "socket-key",
    "udid": "app-udid",
}
LOCAL_OPTIONS = {
    "mode": "full_local",
    "advertise_ip": HA_IP,
    "dns_server": True,
    "upstream_dns": "1.1.1.1",
    "rtsp_port": 8654,
    "rtsp_lan": False,
    "max_watch_minutes": 10,
    "event_pictures": True,
    "motion_picture_interval": 5,
    "proxy_port_80": False,
    "storage_confirmed": False,
}


@pytest.fixture
def expected_lingering_timers() -> bool:
    """The coordinator does not cancel its 0.5 s refresh timer when Home Assistant stops."""
    return True


@pytest.fixture(autouse=True)
def _custom_integrations(enable_custom_integrations: None) -> None:
    """Load the integration of this repository."""


@pytest.fixture(autouse=True)
def _fake_servers() -> Generator[None]:
    fakes.FakeServer.created.clear()
    fakes.FakeServer.start_error.clear()
    yield
    fakes.FakeServer.created.clear()
    fakes.FakeServer.start_error.clear()


@pytest.fixture(autouse=True)
def cloud() -> Generator[dict]:
    """Keep the cloud client offline."""
    base = "custom_components.aiwit.client.AiwitClient"
    with (
        patch(f"{base}.start_background") as start,
        patch(f"{base}.login", return_value={"resultCode": 0}) as login,
        patch(f"{base}.refresh_devices") as refresh,
        patch(f"{base}.list_clips", return_value={"content": {"items": []}}) as clips,
        patch(f"{base}.fetch_event_thumbnail_ex", return_value=None) as thumbnail,
    ):
        yield {
            "start": start,
            "login": login,
            "refresh": refresh,
            "list_clips": clips,
            "thumbnail": thumbnail,
        }


@pytest.fixture(autouse=True)
def _network() -> Generator[None]:
    base = "homeassistant.components.network"
    with (
        patch(f"{base}.async_get_source_ip", return_value=HA_IP),
        patch(f"{base}.async_get_enabled_source_ips", return_value=[HA_IP]),
    ):
        yield


@pytest.fixture(autouse=True)
def picture_folder(tmp_path: Path) -> Generator[Path]:
    """Keep the pictures of a test out of the shared configuration folder."""
    folder = tmp_path / "private"
    with patch(
        "custom_components.aiwit.picture_store.private_folder", return_value=folder
    ):
        yield folder


@pytest.fixture(autouse=True)
def blocked_ports() -> Generator[Mock]:
    """Let the flows find every port free."""
    with patch(
        "custom_components.aiwit.config_flow.find_blocked_ports",
        return_value=BlockedPorts([], []),
    ) as find:
        yield find


@pytest.fixture(autouse=True)
def router_dns() -> Generator[AsyncMock]:
    """Let the router send every name to Home Assistant."""
    with patch(
        "custom_components.aiwit.local.manager.async_resolve", return_value={HA_IP}
    ) as resolve:
        yield resolve


def make_entry(options: dict | None = None, **kwargs) -> MockConfigEntry:
    kwargs.setdefault("data", ENTRY_DATA)
    kwargs.setdefault("unique_id", kwargs["data"].get("username"))
    kwargs.setdefault("title", "Aiwit (user@example.com)")
    kwargs.setdefault("minor_version", 3)
    return MockConfigEntry(domain=DOMAIN, options=options or {}, **kwargs)


async def setup(hass: HomeAssistant, entry: MockConfigEntry) -> bool:
    entry.add_to_hass(hass)
    result = await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return result

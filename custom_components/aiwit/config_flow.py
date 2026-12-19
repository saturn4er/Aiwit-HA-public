"""Config flow for Aiwit / EKEN."""

from __future__ import annotations

from functools import partial
import ipaddress
import logging
import os
from pathlib import Path
import uuid
from typing import Any

import voluptuous as vol

from homeassistant import config_entries
from homeassistant.components import network
from homeassistant.config_entries import ConfigEntry, ConfigFlowResult, OptionsFlow
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import HomeAssistant, callback
from homeassistant.data_entry_flow import section
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.selector import (
    BooleanSelector,
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)
from homeassistant.helpers.translation import async_get_translations

from .client import AiwitClient, LoginRefused
from .const import (
    CAMERA_HOST,
    CONF_ADVERTISE_IP,
    CONF_DNS_SERVER,
    CONF_EVENT_PICTURES,
    CONF_LOCAL_UDID,
    CONF_LOGIN_SIGN_KEY,
    CONF_MAX_WATCH_MINUTES,
    CONF_MODE,
    CONF_MOTION_PICTURE_INTERVAL,
    CONF_PROXY_PORT_80,
    CONF_RTSP_LAN,
    CONF_RTSP_PORT,
    CONF_SOCKET_KEY,
    CONF_STORAGE_CONFIRMED,
    CONF_THUMBNAIL_PATH,
    CONF_UDID,
    CONF_UPSTREAM_DNS,
    DEFAULT_MAX_WATCH_MINUTES,
    DEFAULT_MOTION_PICTURE_INTERVAL,
    DEFAULT_RTSP_PORT,
    DEFAULT_UPSTREAM_DNS,
    DOMAIN,
    MODE_CLOUD,
    MODE_FULL_LOCAL,
)
from .local.manager import BlockedPorts, find_blocked_ports, required_ports
from .local.oss import UPLOAD_HOST
from .pairing import (
    async_clear_issues,
    async_forget_camera,
    expected_camera,
    find_owner,
)
from .sessions import async_keep_session, async_take_session

_LOGGER = logging.getLogger(__name__)

CONF_ADVANCED = "advanced"
CONF_CONFIRM = "confirm"
CONF_DNS = "dns"
DNS_BUILT_IN = "built_in"
DNS_ROUTER = "router"
LOCAL_UNIQUE_ID = "full_local"
MAX_WATCH_MINUTES = 24 * 60
# Containers of a Docker bridge get their addresses from here.
DOCKER_NETWORK = ipaddress.IPv4Network("172.16.0.0/12")

PASSWORD_SELECTOR = TextSelector(
    TextSelectorConfig(
        type=TextSelectorType.PASSWORD, autocomplete="current-password"
    )
)
KEY_SELECTOR = TextSelector(
    TextSelectorConfig(type=TextSelectorType.PASSWORD, autocomplete="off")
)
USERNAME_SELECTOR = TextSelector(
    TextSelectorConfig(type=TextSelectorType.TEXT, autocomplete="username")
)
MINUTES_SELECTOR = NumberSelector(
    NumberSelectorConfig(
        min=0,
        max=MAX_WATCH_MINUTES,
        mode=NumberSelectorMode.BOX,
        unit_of_measurement="min",
    )
)
PORT_SELECTOR = NumberSelector(
    NumberSelectorConfig(min=1, max=65535, mode=NumberSelectorMode.BOX)
)
DNS_SELECTOR = SelectSelector(
    SelectSelectorConfig(
        options=[DNS_BUILT_IN, DNS_ROUTER],
        mode=SelectSelectorMode.LIST,
        translation_key=CONF_DNS,
    )
)

CLOUD_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_USERNAME): USERNAME_SELECTOR,
        vol.Required(CONF_PASSWORD): PASSWORD_SELECTOR,
        vol.Required(CONF_LOGIN_SIGN_KEY): KEY_SELECTOR,
        vol.Required(CONF_SOCKET_KEY): KEY_SELECTOR,
    }
)


def _client_for(data: dict[str, Any], session_id: str | None = None) -> AiwitClient:
    return AiwitClient(
        data[CONF_USERNAME],
        data[CONF_PASSWORD],
        udid=data[CONF_UDID],
        login_sign_key=data[CONF_LOGIN_SIGN_KEY],
        socket_key=data[CONF_SOCKET_KEY],
        session_id=session_id,
    )


async def async_validate_login(hass: HomeAssistant, data: dict[str, Any]) -> str | None:
    """Try to log in; return the error to show, None if it worked.

    The entry that is set up with the same data goes on with the session.
    """
    client = _client_for(data)
    try:
        await hass.async_add_executor_job(client.login)
    except LoginRefused:
        return "invalid_auth"
    except Exception as err:  # noqa: BLE001
        _LOGGER.warning("Cannot log in to the Aiwit cloud: %s", type(err).__name__)
        return "cannot_connect"
    async_keep_session(hass, data, client.session_id)
    return None


async def async_find_owners(
    hass: HomeAssistant, data: dict[str, Any]
) -> list[ConfigEntry]:
    """Return the entries that serve the cameras of a checked account.

    The list is empty if a camera is free, or if the account has or shows none.
    """
    session_id = async_take_session(hass, data)
    client = _client_for(data, session_id)
    await hass.async_add_executor_job(partial(client.refresh_devices, renew=False))
    owners = [find_owner(hass, udid) for udid in client.listed_devices]
    if owners and all(owners):
        return list({owner.entry_id: owner for owner in owners}.values())
    async_keep_session(hass, data, session_id)
    return []


def _account_title(username: str) -> str:
    return f"Aiwit ({username})"


class LocalSettingsStep:
    """The full-local steps, shared by the config flow and the options flow."""

    _new_options: dict[str, Any]

    @property
    def _own_entry(self) -> ConfigEntry | None:
        """Return the entry being changed."""
        return None

    @property
    def _is_new_mode(self) -> bool:
        """Whether the form turns the full-local mode on."""
        own = self._own_entry
        return own is None or own.options.get(CONF_MODE) != MODE_FULL_LOCAL

    async def _async_finish_local(self) -> ConfigFlowResult:
        """Store the settings held in `_new_options`."""
        raise NotImplementedError

    async def async_step_full_local(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for the settings of the full-local mode."""
        errors: dict[str, str] = {}
        blocked: list[str] = []
        stored = self._new_options
        detected, is_certain = await self._async_detect_ip()
        shown_ip = stored.get(CONF_ADVERTISE_IP) or detected
        # The address is an advanced setting unless Home Assistant has to guess it.
        ask_ip = not (is_certain or stored.get(CONF_ADVERTISE_IP))

        if user_input is not None:
            flat = {**user_input, **user_input.get(CONF_ADVANCED, {})}
            settings = {
                CONF_ADVERTISE_IP: flat[CONF_ADVERTISE_IP].strip(),
                CONF_DNS_SERVER: flat[CONF_DNS] == DNS_BUILT_IN,
                CONF_UPSTREAM_DNS: flat[CONF_UPSTREAM_DNS].strip(),
                CONF_RTSP_PORT: int(flat[CONF_RTSP_PORT]),
                CONF_RTSP_LAN: flat[CONF_RTSP_LAN],
                CONF_MAX_WATCH_MINUTES: int(flat[CONF_MAX_WATCH_MINUTES]),
                CONF_EVENT_PICTURES: flat[CONF_EVENT_PICTURES],
                CONF_MOTION_PICTURE_INTERVAL: int(flat[CONF_MOTION_PICTURE_INTERVAL]),
                CONF_PROXY_PORT_80: flat[CONF_PROXY_PORT_80],
                CONF_STORAGE_CONFIRMED: flat[CONF_STORAGE_CONFIRMED],
            }
            shown_ip = settings[CONF_ADVERTISE_IP]
            if error := await self._async_check_local(settings):
                errors["base"] = error
            if not flat.get(CONF_CONFIRM, True):
                errors[CONF_CONFIRM] = "confirm_required"
            if error := await async_check_folder(self.hass, flat):
                errors[CONF_THUMBNAIL_PATH] = error
            if not errors:
                found = await self._async_find_blocked(settings)
                if found.forbidden:
                    blocked = found.forbidden
                    errors["base"] = "ports_forbidden"
                elif found.in_use:
                    blocked = found.in_use
                    errors["base"] = "ports_in_use"
            if not errors:
                self._new_options = {
                    **with_picture_folder(stored, flat),
                    **settings,
                    CONF_MODE: MODE_FULL_LOCAL,
                }
                if not self._is_new_mode:
                    return await self._async_finish_local()
                if settings[CONF_DNS_SERVER]:
                    return await self.async_step_built_in_dns()
                return await self.async_step_router_dns()

        ip_field = {vol.Required(CONF_ADVERTISE_IP): TextSelector()}
        schema = vol.Schema(
            {
                **(ip_field if ask_ip else {}),
                vol.Required(CONF_DNS): DNS_SELECTOR,
                vol.Required(CONF_EVENT_PICTURES): BooleanSelector(),
                vol.Optional(CONF_THUMBNAIL_PATH): TextSelector(),
                vol.Required(CONF_MAX_WATCH_MINUTES): MINUTES_SELECTOR,
                vol.Required(CONF_ADVANCED): section(
                    vol.Schema(
                        {
                            **({} if ask_ip else ip_field),
                            vol.Required(CONF_UPSTREAM_DNS): TextSelector(),
                            vol.Required(CONF_RTSP_PORT): PORT_SELECTOR,
                            vol.Required(CONF_RTSP_LAN): BooleanSelector(),
                            vol.Required(
                                CONF_MOTION_PICTURE_INTERVAL
                            ): MINUTES_SELECTOR,
                            vol.Required(CONF_PROXY_PORT_80): BooleanSelector(),
                            vol.Required(CONF_STORAGE_CONFIRMED): BooleanSelector(),
                        }
                    ),
                    {"collapsed": not errors},
                ),
                **(
                    {vol.Required(CONF_CONFIRM, default=False): BooleanSelector()}
                    if self._is_new_mode
                    else {}
                ),
            }
        )
        suggested = user_input or {
            CONF_ADVERTISE_IP: shown_ip,
            CONF_DNS: DNS_BUILT_IN if stored.get(CONF_DNS_SERVER, True) else DNS_ROUTER,
            CONF_EVENT_PICTURES: stored.get(CONF_EVENT_PICTURES, True),
            CONF_THUMBNAIL_PATH: stored.get(CONF_THUMBNAIL_PATH, ""),
            CONF_MAX_WATCH_MINUTES: stored.get(
                CONF_MAX_WATCH_MINUTES, DEFAULT_MAX_WATCH_MINUTES
            ),
            CONF_ADVANCED: {
                CONF_ADVERTISE_IP: shown_ip,
                CONF_UPSTREAM_DNS: stored.get(CONF_UPSTREAM_DNS, DEFAULT_UPSTREAM_DNS),
                CONF_RTSP_PORT: stored.get(CONF_RTSP_PORT, DEFAULT_RTSP_PORT),
                CONF_RTSP_LAN: stored.get(CONF_RTSP_LAN, False),
                CONF_MOTION_PICTURE_INTERVAL: stored.get(
                    CONF_MOTION_PICTURE_INTERVAL, DEFAULT_MOTION_PICTURE_INTERVAL
                ),
                CONF_PROXY_PORT_80: stored.get(CONF_PROXY_PORT_80, False),
                CONF_STORAGE_CONFIRMED: stored.get(CONF_STORAGE_CONFIRMED, False),
            },
        }
        return self.async_show_form(
            step_id="full_local",
            data_schema=self.add_suggested_values_to_schema(schema, suggested),
            errors=errors,
            description_placeholders={
                **self._dns_records(shown_ip),
                "ports": ", ".join(blocked),
            },
        )

    async def async_step_built_in_dns(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Tell how the camera gets the DNS server of Home Assistant."""
        return await self._async_show_records("built_in_dns", user_input)

    async def async_step_router_dns(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Show the DNS records that the router needs."""
        return await self._async_show_records("router_dns", user_input)

    async def _async_show_records(
        self, step_id: str, user_input: dict[str, Any] | None
    ) -> ConfigFlowResult:
        if user_input is not None:
            return await self._async_finish_local()
        return self.async_show_form(
            step_id=step_id,
            data_schema=vol.Schema({}),
            description_placeholders=self._dns_records(
                self._new_options[CONF_ADVERTISE_IP]
            ),
            last_step=True,
        )

    @staticmethod
    def _dns_records(ip: str) -> dict[str, str]:
        return {"camera_host": CAMERA_HOST, "storage_host": UPLOAD_HOST, "ip": ip or "?"}

    async def _async_detect_ip(self) -> tuple[str, bool]:
        """Return the address of Home Assistant, and whether the camera can surely use it.

        The address is empty if it is unknown or belongs to a container.
        """
        try:
            detected = await network.async_get_source_ip(self.hass)
        except HomeAssistantError:
            detected = None
        if not detected or not _is_usable_ipv4(detected):
            return "", False
        if ipaddress.IPv4Address(detected) in DOCKER_NETWORK:
            return "", False
        others = {
            str(ip)
            for ip in await network.async_get_enabled_source_ips(self.hass)
            if _is_usable_ipv4(str(ip))
        } - {detected}
        return detected, not others

    async def _async_check_local(self, settings: dict[str, Any]) -> str | None:
        own_ips = {
            str(ip) for ip in await network.async_get_enabled_source_ips(self.hass)
        }
        own_ips.add(settings[CONF_ADVERTISE_IP])
        if self._is_local_mode_taken():
            return "local_already_used"
        if not _is_usable_ipv4(settings[CONF_ADVERTISE_IP]):
            return "invalid_advertise_ip"
        if settings[CONF_DNS_SERVER]:
            if not _is_usable_ipv4(settings[CONF_UPSTREAM_DNS]):
                return "invalid_upstream_dns"
            if settings[CONF_UPSTREAM_DNS] in own_ips:
                return "upstream_is_self"
        return None

    async def _async_find_blocked(self, settings: dict[str, Any]) -> BlockedPorts:
        """Return the ports that the settings need and that cannot be opened."""
        needed = _ports_of(settings)
        if not self._is_new_mode:
            held = _ports_of(self._own_entry.options)
            needed = [port for port in needed if port not in held]
        return await self.hass.async_add_executor_job(find_blocked_ports, needed)

    def _is_local_mode_taken(self) -> bool:
        return any(
            entry is not self._own_entry
            and entry.options.get(CONF_MODE) == MODE_FULL_LOCAL
            for entry in self.hass.config_entries.async_entries(DOMAIN)
        )


class ConfigFlow(LocalSettingsStep, config_entries.ConfigFlow, domain=DOMAIN):
    """Handle a config flow for Aiwit."""

    VERSION = 1
    MINOR_VERSION = 3

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Choose between a setup without an account and the vendor cloud."""
        return self.async_show_menu(step_id="user", menu_options=["full_local", "cloud"])

    async def async_step_full_local(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Set up the full-local mode without an Aiwit account."""
        await self.async_set_unique_id(LOCAL_UNIQUE_ID)
        self._abort_if_unique_id_configured()
        if self._is_local_mode_taken():
            return self.async_abort(reason="local_already_used")
        if user_input is None:
            self._new_options = {}
        return await super().async_step_full_local(user_input)

    async def _async_finish_local(self) -> ConfigFlowResult:
        return self.async_create_entry(
            title="Aiwit (full-local)", data={}, options=self._new_options
        )

    async def async_step_cloud(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Set up an Aiwit account."""
        errors: dict[str, str] = {}
        if user_input is not None:
            data = {
                **{key: value.strip() for key, value in user_input.items()},
                CONF_PASSWORD: user_input[CONF_PASSWORD],
                CONF_UDID: str(uuid.uuid4()),
            }
            # A login would end the session of the entry that already has the account.
            await self.async_set_unique_id(data[CONF_USERNAME].lower())
            self._abort_if_unique_id_configured()
            if error := await async_validate_login(self.hass, data):
                errors["base"] = error
            elif owners := await async_find_owners(self.hass, data):
                return self.async_abort(
                    reason="cameras_taken",
                    description_placeholders={
                        "owners": ", ".join(owner.title for owner in owners)
                    },
                )
            else:
                return self.async_create_entry(
                    title=_account_title(data[CONF_USERNAME]), data=data
                )
        return self.async_show_form(
            step_id="cloud",
            data_schema=self.add_suggested_values_to_schema(CLOUD_SCHEMA, user_input),
            errors=errors,
        )

    async def async_step_reauth(
        self, entry_data: dict[str, Any]
    ) -> ConfigFlowResult:
        """The cloud refused the login, or the client keys are missing."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for the password, and for the client keys if they are missing."""
        errors: dict[str, str] = {}
        entry = self.hass.config_entries.async_get_entry(self.context["entry_id"])
        if entry is None:
            return self.async_abort(reason="unknown")

        if user_input is not None:
            data = {
                **entry.data,
                CONF_PASSWORD: user_input[CONF_PASSWORD],
                CONF_UDID: entry.data.get(CONF_UDID) or str(uuid.uuid4()),
                **_entered_keys(user_input, entry),
            }
            if not (data[CONF_LOGIN_SIGN_KEY] and data[CONF_SOCKET_KEY]):
                errors["base"] = "keys_required"
            elif error := await async_validate_login(self.hass, data):
                errors["base"] = error
            else:
                self.hass.config_entries.async_update_entry(entry, data=data)
                await self.hass.config_entries.async_reload(entry.entry_id)
                return self.async_abort(reason="reauth_successful")

        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_PASSWORD): PASSWORD_SELECTOR,
                    vol.Required(CONF_ADVANCED): _keys_section(entry),
                }
            ),
            errors=errors,
            description_placeholders={"username": entry.data.get(CONF_USERNAME, "")},
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        """Get the options flow for this handler."""
        return OptionsFlowHandler()


class OptionsFlowHandler(LocalSettingsStep, OptionsFlow):
    """Options: the mode first, then the settings of that mode.

    The credentials stay in the data of the entry in both modes.
    """

    _data_changes: dict[str, Any]
    _entry_updates: dict[str, Any]
    _forget_camera = False

    @property
    def _own_entry(self) -> ConfigEntry:
        return self.config_entry

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Choose the mode to set up, or forget the paired camera."""
        entry = self.config_entry
        self._data_changes = {}
        self._entry_updates = {}
        self._new_options = dict(entry.options)
        mode = entry.options.get(CONF_MODE, MODE_CLOUD)
        camera = expected_camera(self.hass, entry)
        menu = [MODE_FULL_LOCAL, MODE_CLOUD]
        if mode == MODE_FULL_LOCAL and camera:
            menu.append("forget_camera")
        names = await async_get_translations(
            self.hass, self.hass.config.language, "selector", {DOMAIN}
        )
        return self.async_show_menu(
            step_id="init",
            menu_options=menu,
            description_placeholders={
                "mode": names.get(f"component.{DOMAIN}.selector.mode.options.{mode}", mode),
                "camera": camera or "–",
            },
        )

    async def async_step_cloud(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Change the account, or switch to the cloud mode."""
        entry = self.config_entry
        errors: dict[str, str] = {}
        if user_input is not None:
            username = user_input[CONF_USERNAME].strip()
            data = {
                CONF_USERNAME: username,
                CONF_PASSWORD: user_input.get(CONF_PASSWORD)
                or entry.data.get(CONF_PASSWORD, ""),
                CONF_UDID: entry.data.get(CONF_UDID) or str(uuid.uuid4()),
                **_entered_keys(user_input, entry),
            }
            is_changed = any(entry.data.get(key) != value for key, value in data.items())
            if not data[CONF_PASSWORD]:
                errors[CONF_PASSWORD] = "password_required"
            elif not (data[CONF_LOGIN_SIGN_KEY] and data[CONF_SOCKET_KEY]):
                errors["base"] = "keys_required"
            elif self._is_account_taken(username):
                errors["base"] = "already_configured"
            elif is_changed and (error := await async_validate_login(self.hass, data)):
                errors["base"] = error
            if error := await async_check_folder(self.hass, user_input):
                errors[CONF_THUMBNAIL_PATH] = error
            if not errors:
                if is_changed:
                    self._data_changes = data
                    self._entry_updates = {
                        "title": _account_title(username),
                        "unique_id": username.lower(),
                    }
                self._new_options = {
                    **with_picture_folder(self._new_options, user_input),
                    CONF_MAX_WATCH_MINUTES: int(user_input[CONF_MAX_WATCH_MINUTES]),
                    CONF_MODE: MODE_CLOUD,
                }
                return await self._async_save()

        schema = vol.Schema(
            {
                vol.Required(CONF_USERNAME): USERNAME_SELECTOR,
                vol.Optional(CONF_PASSWORD): PASSWORD_SELECTOR,
                vol.Optional(CONF_THUMBNAIL_PATH): TextSelector(),
                vol.Required(CONF_MAX_WATCH_MINUTES): MINUTES_SELECTOR,
                vol.Required(CONF_ADVANCED): _keys_section(entry),
            }
        )
        suggested = user_input or {
            CONF_USERNAME: entry.data.get(CONF_USERNAME, ""),
            CONF_THUMBNAIL_PATH: self._new_options.get(CONF_THUMBNAIL_PATH, ""),
            CONF_MAX_WATCH_MINUTES: self._new_options.get(
                CONF_MAX_WATCH_MINUTES, DEFAULT_MAX_WATCH_MINUTES
            ),
        }
        return self.async_show_form(
            step_id="cloud",
            data_schema=self.add_suggested_values_to_schema(schema, suggested),
            errors=errors,
        )

    async def async_step_forget_camera(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Open the pairing again once the user has confirmed it."""
        if user_input is not None:
            self._forget_camera = True
            return await self._async_save()
        return self.async_show_form(
            step_id="forget_camera",
            data_schema=vol.Schema({}),
            description_placeholders={
                "camera": expected_camera(self.hass, self.config_entry) or "–"
            },
        )

    def _is_account_taken(self, username: str) -> bool:
        return any(
            entry is not self.config_entry and entry.unique_id == username.lower()
            for entry in self.hass.config_entries.async_entries(DOMAIN)
        )

    async def _async_finish_local(self) -> ConfigFlowResult:
        return await self._async_save()

    async def _async_save(self) -> ConfigFlowResult:
        """Store data and options in one update and reload once if they changed."""
        entry = self.config_entry
        if self._forget_camera:
            async_forget_camera(self.hass, entry)
            self._data_changes[CONF_LOCAL_UDID] = None
        if self.hass.config_entries.async_update_entry(
            entry,
            data={**entry.data, **self._data_changes},
            options=self._new_options,
            **self._entry_updates,
        ):
            async_clear_issues(self.hass, entry)
            await self.hass.config_entries.async_reload(entry.entry_id)
        # Home Assistant replaces entry.options with the data returned here.
        return self.async_create_entry(title="", data=self._new_options)


def _folder_error(folder: str) -> str | None:
    path = Path(folder)
    if not path.is_absolute():
        return "folder_not_absolute"
    # The integration creates the missing part of the path.
    while not path.exists() and path != path.parent:
        path = path.parent
    is_writable = path.is_dir() and os.access(path, os.W_OK | os.X_OK)
    return None if is_writable else "folder_not_writable"


async def async_check_folder(
    hass: HomeAssistant, user_input: dict[str, Any]
) -> str | None:
    """Return the error of the entered picture folder; an empty field has none."""
    folder = (user_input.get(CONF_THUMBNAIL_PATH) or "").strip()
    if not folder:
        return None
    return await hass.async_add_executor_job(_folder_error, folder)


def with_picture_folder(
    options: dict[str, Any], user_input: dict[str, Any]
) -> dict[str, Any]:
    """Return the options with the entered folder; an empty field means the default."""
    kept = {key: value for key, value in options.items() if key != CONF_THUMBNAIL_PATH}
    folder = (user_input.get(CONF_THUMBNAIL_PATH) or "").strip()
    return {**kept, CONF_THUMBNAIL_PATH: folder} if folder else kept


def _keys_section(entry: ConfigEntry) -> section:
    """Return the two client keys, unfolded if the entry lacks them."""
    has_keys = entry.data.get(CONF_LOGIN_SIGN_KEY) and entry.data.get(CONF_SOCKET_KEY)
    return section(
        vol.Schema(
            {
                vol.Optional(CONF_LOGIN_SIGN_KEY): KEY_SELECTOR,
                vol.Optional(CONF_SOCKET_KEY): KEY_SELECTOR,
            }
        ),
        {"collapsed": bool(has_keys)},
    )


def _entered_keys(user_input: dict[str, Any], entry: ConfigEntry) -> dict[str, str]:
    """Return the two client keys; an empty field keeps the stored key."""
    entered = user_input.get(CONF_ADVANCED, {})
    return {
        key: (entered.get(key) or "").strip() or entry.data.get(key, "")
        for key in (CONF_LOGIN_SIGN_KEY, CONF_SOCKET_KEY)
    }


def _ports_of(settings: dict[str, Any]) -> list[str]:
    return required_ports(
        settings.get(CONF_RTSP_PORT, DEFAULT_RTSP_PORT),
        settings.get(CONF_DNS_SERVER, True),
    )


def _is_usable_ipv4(value: str) -> bool:
    try:
        ip = ipaddress.IPv4Address(value)
    except ValueError:
        return False
    return not (ip.is_loopback or ip.is_unspecified or ip.is_multicast)

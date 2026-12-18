"""Config flow for Aiwit / EKEN."""

from __future__ import annotations

import ipaddress
import logging
import re
import uuid
from typing import Any

import voluptuous as vol

from homeassistant import config_entries
from homeassistant.components import network
from homeassistant.config_entries import ConfigEntry, ConfigFlowResult, OptionsFlow
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.selector import (
    BooleanSelector,
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    SelectSelector,
    SelectSelectorConfig,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from homeassistant.util import dt as dt_util

from .client import AiwitClient
from .clip_archive import find_latest_pk, is_valid_pk
from .const import (
    CONF_ADVERTISE_IP,
    CONF_CAMERA_HOST,
    CONF_DNS_SERVER,
    CONF_LOCAL_UDID,
    CONF_LOGIN_SIGN_KEY,
    CONF_MAX_WATCH_MINUTES,
    CONF_MODE,
    CONF_PK,
    CONF_RTSP_LAN,
    CONF_RTSP_PORT,
    CONF_SOCKET_KEY,
    CONF_THUMBNAIL_PATH,
    CONF_UDID,
    CONF_UPSTREAM_DNS,
    DEFAULT_CAMERA_HOST,
    DEFAULT_MAX_WATCH_MINUTES,
    DEFAULT_RTSP_PORT,
    DEFAULT_UPSTREAM_DNS,
    DOMAIN,
    MODE_CLOUD,
    MODE_FULL_LOCAL,
)
from .pairing import (
    async_clear_issues,
    async_remove_camera,
    expected_camera,
    known_udids,
)

_LOGGER = logging.getLogger(__name__)

CONF_CONFIRM = "confirm"
CONF_FORGET_CAMERA = "forget_camera"
LOCAL_UNIQUE_ID = "full_local"
MAX_WATCH_MINUTES = 24 * 60
HOSTNAME_RE = re.compile(
    r"(?=.{1,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]([a-z0-9-]{0,61}[a-z0-9])?"
)

STEP_USER_DATA_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_USERNAME): str,
        vol.Required(CONF_PASSWORD): str,
        vol.Required(CONF_LOGIN_SIGN_KEY): str,
        vol.Required(CONF_SOCKET_KEY): str,
        vol.Optional(CONF_UDID): str,
    }
)


async def validate_input(hass: HomeAssistant, data: dict[str, Any]) -> dict[str, Any]:
    """Validate credentials by attempting REST login."""
    udid = data.get(CONF_UDID) or str(uuid.uuid4())
    client = AiwitClient(
        data[CONF_USERNAME],
        data[CONF_PASSWORD],
        udid=udid,
        login_sign_key=(data.get(CONF_LOGIN_SIGN_KEY) or "").strip(),
        socket_key=(data.get(CONF_SOCKET_KEY) or "").strip(),
    )

    def _try_login() -> dict:
        return client.login()

    try:
        payload = await hass.async_add_executor_job(_try_login)
    except Exception as err:  # noqa: BLE001
        _LOGGER.exception("Login failed")
        raise CannotConnect from err

    if payload.get("resultCode") != 0:
        raise InvalidAuth

    return {
        "title": f"Aiwit ({data[CONF_USERNAME]})",
        CONF_UDID: udid,
    }


class LocalSettingsStep:
    """The full-local step, shared by the config flow and the options flow."""

    _new_options: dict[str, Any]
    _pk_marker: type[vol.Marker] = vol.Required

    @property
    def _own_entry(self) -> ConfigEntry | None:
        """Return the entry being changed."""
        return None

    @property
    def _expected_uid(self) -> str | None:
        return expected_camera(self.hass, self._own_entry) if self._own_entry else None

    async def _async_find_pk(self) -> str:
        """Return the media key to use when the form has none."""
        return ""

    async def _async_finish_local(self, forget_camera: bool) -> ConfigFlowResult:
        """Store the settings held in `_new_options`."""
        raise NotImplementedError

    async def async_step_full_local(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Warn about full-local mode and ask for its settings."""
        errors: dict[str, str] = {}

        if user_input is not None:
            settings = {
                CONF_ADVERTISE_IP: user_input[CONF_ADVERTISE_IP].strip(),
                CONF_DNS_SERVER: user_input[CONF_DNS_SERVER],
                CONF_UPSTREAM_DNS: user_input[CONF_UPSTREAM_DNS].strip(),
                CONF_CAMERA_HOST: user_input[CONF_CAMERA_HOST]
                .strip()
                .rstrip(".")
                .lower(),
                CONF_RTSP_PORT: int(user_input[CONF_RTSP_PORT]),
                CONF_RTSP_LAN: user_input[CONF_RTSP_LAN],
                CONF_MAX_WATCH_MINUTES: int(user_input[CONF_MAX_WATCH_MINUTES]),
            }
            pk = (user_input.get(CONF_PK) or "").strip()
            errors = await self._async_validate_local(settings, pk)
            if not user_input[CONF_CONFIRM]:
                errors[CONF_CONFIRM] = "confirm_required"
            if not errors and not pk:
                pk = await self._async_find_pk()
                if not pk:
                    errors[CONF_PK] = "pk_not_found"
            if not errors:
                self._new_options |= {
                    **settings,
                    CONF_PK: pk,
                    CONF_MODE: MODE_FULL_LOCAL,
                }
                return await self._async_finish_local(
                    user_input.get(CONF_FORGET_CAMERA, False)
                )

        port_selector = NumberSelector(
            NumberSelectorConfig(min=1, max=65535, mode=NumberSelectorMode.BOX)
        )
        minutes_selector = NumberSelector(
            NumberSelectorConfig(
                min=0,
                max=MAX_WATCH_MINUTES,
                mode=NumberSelectorMode.BOX,
                unit_of_measurement="min",
            )
        )
        password_selector = TextSelector(
            TextSelectorConfig(type=TextSelectorType.PASSWORD, autocomplete="off")
        )
        schema = vol.Schema(
            {
                vol.Required(CONF_ADVERTISE_IP): TextSelector(),
                vol.Required(CONF_DNS_SERVER, default=True): BooleanSelector(),
                vol.Required(CONF_UPSTREAM_DNS): TextSelector(),
                vol.Required(CONF_CAMERA_HOST): TextSelector(),
                self._pk_marker(CONF_PK): password_selector,
                vol.Required(CONF_RTSP_PORT): port_selector,
                vol.Required(CONF_RTSP_LAN, default=False): BooleanSelector(),
                vol.Required(
                    CONF_MAX_WATCH_MINUTES, default=DEFAULT_MAX_WATCH_MINUTES
                ): minutes_selector,
                **(
                    {vol.Required(CONF_FORGET_CAMERA, default=False): BooleanSelector()}
                    if self._expected_uid
                    else {}
                ),
                vol.Required(CONF_CONFIRM, default=False): BooleanSelector(),
            }
        )
        suggested = user_input or {
            CONF_ADVERTISE_IP: self._new_options.get(CONF_ADVERTISE_IP)
            or await self._async_detect_ip(),
            CONF_DNS_SERVER: self._new_options.get(CONF_DNS_SERVER, True),
            CONF_UPSTREAM_DNS: self._new_options.get(
                CONF_UPSTREAM_DNS, DEFAULT_UPSTREAM_DNS
            ),
            CONF_CAMERA_HOST: self._new_options.get(
                CONF_CAMERA_HOST, DEFAULT_CAMERA_HOST
            ),
            CONF_RTSP_PORT: self._new_options.get(CONF_RTSP_PORT, DEFAULT_RTSP_PORT),
            CONF_RTSP_LAN: self._new_options.get(CONF_RTSP_LAN, False),
            CONF_MAX_WATCH_MINUTES: self._new_options.get(
                CONF_MAX_WATCH_MINUTES, DEFAULT_MAX_WATCH_MINUTES
            ),
        }
        return self.async_show_form(
            step_id="full_local",
            data_schema=self.add_suggested_values_to_schema(schema, suggested),
            errors=errors,
            description_placeholders={"camera": self._expected_uid or ""},
        )

    async def _async_detect_ip(self) -> str:
        try:
            return await network.async_get_source_ip(self.hass) or ""
        except HomeAssistantError:
            return ""

    async def _async_validate_local(
        self, settings: dict[str, Any], pk: str
    ) -> dict[str, str]:
        errors: dict[str, str] = {}
        own_ips = {
            str(ip) for ip in await network.async_get_enabled_source_ips(self.hass)
        }
        own_ips.add(settings[CONF_ADVERTISE_IP])

        if not _is_usable_ipv4(settings[CONF_ADVERTISE_IP]):
            errors[CONF_ADVERTISE_IP] = "invalid_ip"
        if settings[CONF_DNS_SERVER]:
            if not _is_usable_ipv4(settings[CONF_UPSTREAM_DNS]):
                errors[CONF_UPSTREAM_DNS] = "invalid_ip"
            elif settings[CONF_UPSTREAM_DNS] in own_ips:
                errors[CONF_UPSTREAM_DNS] = "upstream_is_self"
        if not HOSTNAME_RE.fullmatch(settings[CONF_CAMERA_HOST]):
            errors[CONF_CAMERA_HOST] = "invalid_host"
        if pk and not is_valid_pk(pk):
            errors[CONF_PK] = "invalid_pk"
        if self._is_local_mode_taken():
            errors["base"] = "local_already_used"
        return errors

    def _is_local_mode_taken(self) -> bool:
        return any(
            entry is not self._own_entry
            and entry.options.get(CONF_MODE) == MODE_FULL_LOCAL
            for entry in self.hass.config_entries.async_entries(DOMAIN)
        )


class ConfigFlow(LocalSettingsStep, config_entries.ConfigFlow, domain=DOMAIN):
    """Handle a config flow for Aiwit."""

    VERSION = 1

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Choose between the vendor cloud and a setup without an account."""
        return self.async_show_menu(
            step_id="user", menu_options=["account", "full_local"]
        )

    async def async_step_full_local(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Set up the full-local mode without an Aiwit account."""
        await self.async_set_unique_id(LOCAL_UNIQUE_ID)
        self._abort_if_unique_id_configured()
        if self._is_local_mode_taken():
            return self.async_abort(reason="local_already_used")
        self._new_options = {}
        return await super().async_step_full_local(user_input)

    async def _async_finish_local(self, forget_camera: bool) -> ConfigFlowResult:
        return self.async_create_entry(
            title="Aiwit (full-local)", data={}, options=self._new_options
        )

    async def async_step_account(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}

        if user_input is not None:
            try:
                info = await validate_input(self.hass, user_input)
            except CannotConnect:
                errors["base"] = "cannot_connect"
            except InvalidAuth:
                errors["base"] = "invalid_auth"
            except Exception:  # noqa: BLE001
                _LOGGER.exception("Unexpected exception")
                errors["base"] = "unknown"
            else:
                await self.async_set_unique_id(user_input[CONF_USERNAME].lower())
                self._abort_if_unique_id_configured()
                data = {
                    CONF_USERNAME: user_input[CONF_USERNAME],
                    CONF_PASSWORD: user_input[CONF_PASSWORD],
                    CONF_LOGIN_SIGN_KEY: user_input[CONF_LOGIN_SIGN_KEY].strip(),
                    CONF_SOCKET_KEY: user_input[CONF_SOCKET_KEY].strip(),
                    CONF_UDID: info[CONF_UDID],
                }
                return self.async_create_entry(title=info["title"], data=data)

        return self.async_show_form(
            step_id="account",
            data_schema=STEP_USER_DATA_SCHEMA,
            errors=errors,
        )

    async def async_step_reauth(
        self, entry_data: dict[str, Any]
    ) -> ConfigFlowResult:
        """Entry without client keys (created before 0.7.12): ask for them."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        entry = self.hass.config_entries.async_get_entry(self.context["entry_id"])
        if entry is None:
            return self.async_abort(reason="unknown")

        if user_input is not None:
            new_data = {
                **entry.data,
                CONF_LOGIN_SIGN_KEY: user_input[CONF_LOGIN_SIGN_KEY].strip(),
                CONF_SOCKET_KEY: user_input[CONF_SOCKET_KEY].strip(),
            }
            try:
                await validate_input(self.hass, new_data)
            except CannotConnect:
                errors["base"] = "cannot_connect"
            except InvalidAuth:
                errors["base"] = "invalid_auth"
            except Exception:  # noqa: BLE001
                _LOGGER.exception("Unexpected exception")
                errors["base"] = "unknown"
            else:
                self.hass.config_entries.async_update_entry(entry, data=new_data)
                await self.hass.config_entries.async_reload(entry.entry_id)
                return self.async_abort(reason="reauth_successful")

        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_LOGIN_SIGN_KEY): str,
                    vol.Required(CONF_SOCKET_KEY): str,
                }
            ),
            errors=errors,
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        """Get the options flow for this handler."""
        return OptionsFlowHandler()


class OptionsFlowHandler(LocalSettingsStep, OptionsFlow):
    """Options: credentials (data), thumbnail output directory and mode (options).

    Password may be left blank to keep the current one.
    Thumbnail path empty = default <config>/www/aiwit.
    Full-local mode has its own step with a warning and its settings.
    An entry without an account only has that step and the way to the cloud mode.
    """

    _data_changes: dict[str, Any]
    _entry_updates: dict[str, Any]
    _forget_camera = False
    _pk_marker = vol.Optional

    @property
    def _own_entry(self) -> ConfigEntry:
        return self.config_entry

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Manage options."""
        errors: dict[str, str] = {}
        entry = self.config_entry
        if not entry.data.get(CONF_USERNAME):
            return await self.async_step_local_entry()

        current_username = entry.data.get(CONF_USERNAME, "")
        current_password = entry.data.get(CONF_PASSWORD, "")
        current_udid = entry.data.get(CONF_UDID)
        current_login_key = entry.data.get(CONF_LOGIN_SIGN_KEY, "")
        current_socket_key = entry.data.get(CONF_SOCKET_KEY, "")
        current_thumb = (
            entry.options.get(CONF_THUMBNAIL_PATH)
            or entry.data.get(CONF_THUMBNAIL_PATH)
            or ""
        )

        current_mode = entry.options.get(CONF_MODE, MODE_CLOUD)

        if user_input is not None:
            new_username = (user_input.get(CONF_USERNAME) or "").strip()
            new_password = user_input.get(CONF_PASSWORD) or ""
            new_thumb = (user_input.get(CONF_THUMBNAIL_PATH) or "").strip()
            new_login_key = (
                user_input.get(CONF_LOGIN_SIGN_KEY) or ""
            ).strip() or current_login_key
            new_socket_key = (
                user_input.get(CONF_SOCKET_KEY) or ""
            ).strip() or current_socket_key

            # Leave password blank = keep the existing one
            if not new_password:
                new_password = current_password

            username_changed = new_username.lower() != (current_username or "").lower()
            password_changed = new_password != current_password
            keys_changed = (
                new_login_key != current_login_key
                or new_socket_key != current_socket_key
            )

            # Validate credentials only if login/password changed
            need_auth_check = username_changed or password_changed or keys_changed
            info_title = entry.title
            if need_auth_check:
                data_to_validate = {
                    CONF_USERNAME: new_username,
                    CONF_PASSWORD: new_password,
                    CONF_LOGIN_SIGN_KEY: new_login_key,
                    CONF_SOCKET_KEY: new_socket_key,
                    CONF_UDID: current_udid,
                }
                try:
                    info = await validate_input(self.hass, data_to_validate)
                    info_title = info["title"]
                except CannotConnect:
                    errors["base"] = "cannot_connect"
                except InvalidAuth:
                    errors["base"] = "invalid_auth"
                except Exception:  # noqa: BLE001
                    _LOGGER.exception("Unexpected exception during options validation")
                    errors["base"] = "unknown"
                if not errors and self._is_account_taken(new_username):
                    errors["base"] = "already_configured"

            if not errors:
                self._data_changes = {}
                self._entry_updates = {}
                if need_auth_check:
                    self._data_changes = {
                        CONF_USERNAME: new_username,
                        CONF_PASSWORD: new_password,
                        CONF_LOGIN_SIGN_KEY: new_login_key,
                        CONF_SOCKET_KEY: new_socket_key,
                        CONF_UDID: current_udid,
                    }
                    new_unique = new_username.lower()
                    self._entry_updates = {"title": info_title}
                    if entry.unique_id != new_unique:
                        self._entry_updates["unique_id"] = new_unique

                self._new_options = dict(entry.options)
                if new_thumb != current_thumb:
                    self._new_options[CONF_THUMBNAIL_PATH] = new_thumb
                new_mode = user_input.get(CONF_MODE, current_mode)
                if new_mode == MODE_FULL_LOCAL:
                    return await self.async_step_full_local()
                if new_mode != current_mode:
                    self._new_options[CONF_MODE] = new_mode
                return await self._async_save()

        schema = vol.Schema(
            {
                vol.Required(CONF_USERNAME, default=current_username): TextSelector(
                    TextSelectorConfig(
                        type=TextSelectorType.TEXT, autocomplete="username"
                    )
                ),
                vol.Optional(CONF_PASSWORD, default=""): TextSelector(
                    TextSelectorConfig(
                        type=TextSelectorType.PASSWORD,
                        autocomplete="current-password",
                    )
                ),
                vol.Optional(
                    CONF_LOGIN_SIGN_KEY, default=current_login_key
                ): TextSelector(TextSelectorConfig(type=TextSelectorType.TEXT)),
                vol.Optional(
                    CONF_SOCKET_KEY, default=current_socket_key
                ): TextSelector(TextSelectorConfig(type=TextSelectorType.TEXT)),
                vol.Optional(CONF_THUMBNAIL_PATH, default=current_thumb): TextSelector(
                    TextSelectorConfig(type=TextSelectorType.TEXT)
                ),
                vol.Required(
                    CONF_MODE, default=(user_input or {}).get(CONF_MODE, current_mode)
                ): SelectSelector(
                    SelectSelectorConfig(
                        options=[MODE_CLOUD, MODE_FULL_LOCAL],
                        translation_key=CONF_MODE,
                    )
                ),
            }
        )

        return self.async_show_form(
            step_id="init",
            data_schema=schema,
            errors=errors,
        )

    async def async_step_local_entry(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Offer the options of an entry without an account."""
        self._data_changes = {}
        self._entry_updates = {}
        self._new_options = dict(self.config_entry.options)
        return self.async_show_menu(
            step_id="local_entry", menu_options=["full_local", "account"]
        )

    async def async_step_account(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Give an entry without an account one, and switch it to the cloud mode."""
        errors: dict[str, str] = {}
        if user_input is not None:
            try:
                info = await validate_input(self.hass, user_input)
            except CannotConnect:
                errors["base"] = "cannot_connect"
            except InvalidAuth:
                errors["base"] = "invalid_auth"
            except Exception:  # noqa: BLE001
                _LOGGER.exception("Unexpected exception during options validation")
                errors["base"] = "unknown"
            else:
                if self._is_account_taken(user_input[CONF_USERNAME]):
                    errors["base"] = "already_configured"
            if not errors:
                self._data_changes = {
                    CONF_USERNAME: user_input[CONF_USERNAME],
                    CONF_PASSWORD: user_input[CONF_PASSWORD],
                    CONF_LOGIN_SIGN_KEY: user_input[CONF_LOGIN_SIGN_KEY].strip(),
                    CONF_SOCKET_KEY: user_input[CONF_SOCKET_KEY].strip(),
                    CONF_UDID: info[CONF_UDID],
                }
                self._entry_updates = {
                    "title": info["title"],
                    "unique_id": user_input[CONF_USERNAME].lower(),
                }
                self._new_options[CONF_MODE] = MODE_CLOUD
                return await self._async_save()

        return self.async_show_form(
            step_id="account",
            data_schema=self.add_suggested_values_to_schema(
                STEP_USER_DATA_SCHEMA, user_input
            ),
            errors=errors,
        )

    def _is_account_taken(self, username: str) -> bool:
        return any(
            entry is not self.config_entry and entry.unique_id == username.lower()
            for entry in self.hass.config_entries.async_entries(DOMAIN)
        )

    async def _async_find_pk(self) -> str:
        return await self._async_discover_pk() or self._new_options.get(CONF_PK, "")

    async def _async_finish_local(self, forget_camera: bool) -> ConfigFlowResult:
        self._forget_camera = forget_camera
        return await self._async_save()

    async def _async_save(self) -> ConfigFlowResult:
        """Store data and options in one update and reload once if they changed."""
        entry = self.config_entry
        if self._forget_camera:
            self._async_forget_camera()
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

    @callback
    def _async_forget_camera(self) -> None:
        """Open the pairing, and drop the camera unless the account has it too."""
        entry = self.config_entry
        uid = self._expected_uid
        self._data_changes[CONF_LOCAL_UDID] = None
        if uid is None:
            return
        loaded = self.hass.data.get(DOMAIN, {}).get(entry.entry_id)
        client = loaded["client"] if loaded else None
        is_paired = uid == entry.data.get(CONF_LOCAL_UDID)
        if client and (not is_paired or uid in client.known_devices):
            return
        async_remove_camera(self.hass, entry, uid)

    async def _async_discover_pk(self) -> str | None:
        """Look for the media key in the newest cloud clips of the account."""
        entry = self.config_entry
        udids = known_udids(self.hass, entry)
        data = {**entry.data, **self._data_changes}
        if not udids or not data.get(CONF_USERNAME):
            return None
        client = AiwitClient(
            data[CONF_USERNAME],
            data[CONF_PASSWORD],
            udid=data.get(CONF_UDID),
            login_sign_key=data.get(CONF_LOGIN_SIGN_KEY, ""),
            socket_key=data.get(CONF_SOCKET_KEY, ""),
        )

        def _discover() -> str | None:
            client.login()
            return find_latest_pk(client, udids, dt_util.now())

        try:
            return await self.hass.async_add_executor_job(_discover)
        except Exception as err:  # noqa: BLE001
            # The message of a request error holds the URL, which holds the session id.
            _LOGGER.warning(
                "Cannot read the media key from the cloud (%s)", type(err).__name__
            )
            return None


def _is_usable_ipv4(value: str) -> bool:
    try:
        ip = ipaddress.IPv4Address(value)
    except ValueError:
        return False
    return not (ip.is_loopback or ip.is_unspecified or ip.is_multicast)


class CannotConnect(HomeAssistantError):
    """Error to indicate we cannot connect."""


class InvalidAuth(HomeAssistantError):
    """Error to indicate there is invalid auth."""

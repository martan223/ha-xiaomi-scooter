"""Config flow for the Xiaomi Mi Scooter BLE integration."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import voluptuous as vol

from homeassistant.components.bluetooth import (
    BluetoothServiceInfoBleak,
    async_ble_device_from_address,
    async_discovered_service_info,
)
from homeassistant.config_entries import (
    SOURCE_REAUTH,
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.const import CONF_ADDRESS, CONF_SCAN_INTERVAL
from homeassistant.core import callback
from homeassistant.helpers.selector import (
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
)

from .client import (
    AuthRequired,
    InvalidAuth,
    MiAuthError,
    NotBound,
    ScooterClient,
    ScooterConnectionError,
    ScooterError,
)
from .const import (
    CONF_ENERGY_RESET,
    CONF_TOKEN,
    CONF_TRANSPORT,
    DEFAULT_ENERGY_RESET,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    ENERGY_RESET_MODES,
    MAX_SCAN_INTERVAL,
    MIN_SCAN_INTERVAL,
    NINEBOT_MANUFACTURER_ID,
    SCOOTER_NAME_PREFIXES,
)
from .protocol import ProtocolError, Target, Transport

_LOGGER = logging.getLogger(__name__)

REGISTER_TIMEOUT = 150  # seconds for the whole "press the button" dance


def _is_scooter(info: BluetoothServiceInfoBleak) -> bool:
    name = info.name or ""
    if name.startswith(SCOOTER_NAME_PREFIXES):
        return True
    return NINEBOT_MANUFACTURER_ID in info.manufacturer_data and not name.startswith(
        "NBScooter"
    )


def _parse_token(raw: str) -> bytes | None:
    cleaned = "".join(ch for ch in raw.strip().lower() if ch in "0123456789abcdef")
    if len(cleaned) != 24:
        return None
    return bytes.fromhex(cleaned)


class XiaomiScooterConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle a config flow."""

    VERSION = 1

    def __init__(self) -> None:
        """Initialize."""
        self._address: str | None = None
        self._name: str | None = None
        self._discovered: dict[str, str] = {}
        self._transport: Transport | None = None
        self._token: bytes | None = None
        self._register_task: asyncio.Task[bytes] | None = None
        self._register_error: str = "register_failed"
        self._error_detail: str = ""

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        """Options flow."""
        return ScooterOptionsFlow()

    # ------------------------------------------------------------ discovery
    async def async_step_bluetooth(
        self, discovery_info: BluetoothServiceInfoBleak
    ) -> ConfigFlowResult:
        """Scooter found by the bluetooth integration."""
        await self.async_set_unique_id(discovery_info.address)
        self._abort_if_unique_id_configured()
        self._address = discovery_info.address
        self._name = discovery_info.name or discovery_info.address
        self.context["title_placeholders"] = {"name": self._name}
        return await self.async_step_bluetooth_confirm()

    async def async_step_bluetooth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Confirm discovery; then detect the protocol."""
        errors: dict[str, str] = {}
        if user_input is not None:
            result = await self._async_detect(errors)
            if result is not None:
                return result
        return self.async_show_form(
            step_id="bluetooth_confirm",
            description_placeholders={
                "name": self._name or "",
                "error": self._error_detail,
            },
            errors=errors,
        )

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Pick a scooter seen by Home Assistant."""
        errors: dict[str, str] = {}
        if user_input is not None:
            address = user_input[CONF_ADDRESS]
            await self.async_set_unique_id(address, raise_on_progress=False)
            self._abort_if_unique_id_configured()
            self._address = address
            self._name = self._discovered.get(address, address).split(" (")[0]
            result = await self._async_detect(errors)
            if result is not None:
                return result

        current = self._async_current_ids(include_ignore=False)
        for info in async_discovered_service_info(self.hass, connectable=True):
            if info.address in current or not _is_scooter(info):
                continue
            self._discovered[info.address] = f"{info.name} ({info.address})"
        if not self._discovered:
            return self.async_abort(reason="no_devices_found")
        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema(
                {vol.Required(CONF_ADDRESS): vol.In(self._discovered)}
            ),
            description_placeholders={"error": self._error_detail},
            errors=errors,
        )

    # ------------------------------------------------------------ detection
    def _device(self) -> Any:
        assert self._address is not None
        device = async_ble_device_from_address(self.hass, self._address, connectable=True)
        if device is None:
            raise ScooterConnectionError("scooter not seen by any bluetooth adapter")
        return device

    async def _async_detect(self, errors: dict[str, str]) -> ConfigFlowResult | None:
        """Connect and find out which transport the scooter needs."""
        client: ScooterClient | None = None
        try:
            client = ScooterClient(self._device())
            await client.connect()
            try:
                self._transport = await client.authenticate()
                await client.read(Target.ESC, 0x1A, 2)
            except AuthRequired:
                self._transport = Transport.MIAUTH
        except (ScooterError, ProtocolError) as err:
            self._error_detail = f"{type(err).__name__}: {err}"
            _LOGGER.warning(
                "Detection failed for %s: %s ; %s",
                self._address,
                self._error_detail,
                client.diagnostics() if client else "no client",
            )
            errors["base"] = "detect_failed"
            return None
        except Exception as err:
            self._error_detail = f"{type(err).__name__}: {err}"
            _LOGGER.exception("Unexpected error during detection")
            errors["base"] = "detect_failed"
            return None
        finally:
            if client is not None:
                await client.disconnect()

        if self._transport is Transport.MIAUTH:
            return await self.async_step_auth_method()
        self._token = None
        return await self._async_finish()

    # ------------------------------------------------------------ MiAuth
    async def async_step_auth_method(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Scooter uses MiAuth: pick how to get a token."""
        return self.async_show_menu(
            step_id="auth_method", menu_options=["register", "token"]
        )

    async def async_step_token(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Enter an existing token (e.g. from Xiaomi Cloud Tokens Extractor)."""
        errors: dict[str, str] = {}
        if user_input is not None:
            token = _parse_token(user_input[CONF_TOKEN])
            if token is None:
                errors[CONF_TOKEN] = "invalid_token_format"
            else:
                client: ScooterClient | None = None
                try:
                    client = ScooterClient(self._device(), token=token)
                    await client.connect()
                    await client.login(token)
                    await client.read(Target.ESC, 0x1A, 2)
                except InvalidAuth:
                    errors["base"] = "invalid_auth"
                except (ScooterError, ProtocolError) as err:
                    self._error_detail = f"{type(err).__name__}: {err}"
                    _LOGGER.warning(
                        "Token login failed: %s ; %s",
                        self._error_detail,
                        client.diagnostics() if client else "no client",
                    )
                    errors["base"] = "detect_failed"
                except Exception:
                    _LOGGER.exception("Unexpected error during login")
                    errors["base"] = "unknown"
                else:
                    self._token = token
                    self._transport = Transport.MIAUTH
                finally:
                    if client is not None:
                        await client.disconnect()
                if not errors:
                    return await self._async_finish()
        return self.async_show_form(
            step_id="token",
            data_schema=vol.Schema({vol.Required(CONF_TOKEN): str}),
            description_placeholders={"error": self._error_detail},
            errors=errors,
        )

    async def async_step_register(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Explain registration, start it on submit."""
        if user_input is None:
            return self.async_show_form(step_id="register")
        self._register_task = None
        return await self.async_step_register_progress()

    async def async_step_register_progress(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Run the registration in the background."""
        if self._register_task is None:
            self._register_task = self.hass.async_create_task(
                self._async_register(), eager_start=False
            )
        if not self._register_task.done():
            return self.async_show_progress(
                step_id="register_progress",
                progress_action="register",
                progress_task=self._register_task,
            )
        task, self._register_task = self._register_task, None
        try:
            self._token = task.result()
        except NotBound:
            self._register_error = "not_bound"
        except (ScooterError, ProtocolError, TimeoutError) as err:
            _LOGGER.warning("Registration failed: %s", err)
            self._error_detail = f"{type(err).__name__}: {err}"
            self._register_error = "register_failed"
        except Exception:
            _LOGGER.exception("Unexpected error during registration")
            self._register_error = "unknown"
        else:
            self._transport = Transport.MIAUTH
            return self.async_show_progress_done(next_step_id="register_done")
        return self.async_show_progress_done(next_step_id="register_failed")

    async def async_step_register_done(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Registration finished."""
        return await self._async_finish()

    async def async_step_register_failed(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Show the error; submitting retries."""
        if user_input is not None:
            return await self.async_step_register_progress()
        return self.async_show_form(
            step_id="register_failed",
            description_placeholders={"error": self._error_detail},
            errors={"base": self._register_error},
        )

    async def _async_register(self) -> bytes:
        """Register with retries - the scooter waits for a power button press."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + REGISTER_TIMEOUT
        last_err: Exception | None = None
        while loop.time() < deadline:
            try:
                device = self._device()
            except ScooterConnectionError as err:
                last_err = err
                await asyncio.sleep(2)
                continue
            client = ScooterClient(device, step_timeout=6.0)
            try:
                await client.connect()
                token = await client.register()
                await client.login(token)
                await client.read(Target.ESC, 0x1A, 2)
            except NotBound:
                raise
            except (ScooterError, ProtocolError) as err:
                _LOGGER.warning(
                    "Registration attempt failed: %s: %s ; %s",
                    type(err).__name__,
                    err,
                    client.diagnostics(),
                )
                last_err = err
            else:
                return token
            finally:
                await client.disconnect()
            await asyncio.sleep(4)
        raise MiAuthError(f"registration did not complete: {last_err}")

    # ------------------------------------------------------------ finish
    async def _async_finish(self) -> ConfigFlowResult:
        assert self._address is not None
        data: dict[str, Any] = {
            CONF_ADDRESS: self._address,
            CONF_TRANSPORT: str(self._transport or Transport.PLAIN),
        }
        if self._token is not None:
            data[CONF_TOKEN] = self._token.hex()
        if self.source == SOURCE_REAUTH:
            return self.async_update_reload_and_abort(self._get_reauth_entry(), data=data)
        return self.async_create_entry(title=self._name or self._address, data=data)

    # ------------------------------------------------------------ reauth
    async def async_step_reauth(
        self, entry_data: dict[str, Any]
    ) -> ConfigFlowResult:
        """Token rejected or firmware now needs MiAuth."""
        self._address = entry_data[CONF_ADDRESS]
        self._name = self._get_reauth_entry().title
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask the user to switch the scooter on, then re-detect."""
        errors: dict[str, str] = {}
        if user_input is not None:
            result = await self._async_detect(errors)
            if result is not None:
                return result
        return self.async_show_form(
            step_id="reauth_confirm",
            description_placeholders={
                "name": self._name or "",
                "error": self._error_detail,
            },
            errors=errors,
        )


class ScooterOptionsFlow(OptionsFlow):
    """Options: polling interval, energy counter reset."""

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Manage options."""
        if user_input is not None:
            return self.async_create_entry(data=user_input)
        options = self.config_entry.options
        current = options.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL)
        reset = options.get(CONF_ENERGY_RESET, DEFAULT_ENERGY_RESET)
        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_SCAN_INTERVAL, default=current): vol.All(
                        vol.Coerce(int),
                        vol.Range(min=MIN_SCAN_INTERVAL, max=MAX_SCAN_INTERVAL),
                    ),
                    vol.Required(CONF_ENERGY_RESET, default=reset): SelectSelector(
                        SelectSelectorConfig(
                            options=list(ENERGY_RESET_MODES),
                            translation_key=CONF_ENERGY_RESET,
                            mode=SelectSelectorMode.LIST,
                        )
                    ),
                }
            ),
        )

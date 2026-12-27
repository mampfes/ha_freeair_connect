import asyncio
import base64
import logging
import threading
from datetime import datetime, timedelta

import voluptuous as vol
from aiohttp import web
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (ATTR_CONFIGURATION_URL, ATTR_HW_VERSION,
                                 ATTR_IDENTIFIERS, ATTR_MANUFACTURER,
                                 ATTR_MODEL, ATTR_NAME, ATTR_SW_VERSION)
from homeassistant.core import HomeAssistant, ServiceCall, callback
from homeassistant.exceptions import ConfigEntryNotReady, HomeAssistantError
from homeassistant.helpers.dispatcher import dispatcher_send
from homeassistant.helpers.event import (async_call_later,
                                         async_track_time_interval)

from .const import (CONF_LOCAL_SERVER_PORT, CONF_PASSWORD, CONF_SERIAL_NO,
                    CONF_SERVER_MODE, DEFAULT_LOCAL_SERVER_PORT, DOMAIN,
                    UPDATE_SENSORS_SIGNAL)
from .FreeAir import Connect

_LOGGER = logging.getLogger(__name__)


PLATFORMS = ["sensor", "binary_sensor", "number", "select"]


class BluHomeConnectServer:
    def __init__(self, hass: HomeAssistant, port: int = DEFAULT_LOCAL_SERVER_PORT):
        self._hass = hass
        self._port = port
        self._unknown_devices = set()

    @property
    def port(self):
        return self._port

    async def blu_home_index(self, request):
        shell, version = self._parse_s_value(request)
        if not shell:
            return web.Response()
        try:
            # Device uses ';' as base64 padding instead of '='
            b_value = request.rel_url.query["b"].replace(";", "=")
            encrypted_data = base64.b64decode(b_value, altchars="-_")
        except (KeyError, ValueError):
            raise web.HTTPBadRequest() from None
        if len(encrypted_data) < 48 or len(encrypted_data) % 16:
            raise web.HTTPBadRequest()
        shell.parse(encrypted_data, datetime.now(), version, version)
        return web.Response()

    async def blu_home_control(self, request):
        shell, _ = self._parse_s_value(request)
        comfort_level = 5
        operation_mode = 1
        if shell:
            comfort_level = shell.comfort_level() or comfort_level
            operation_mode = shell.operation_mode() or operation_mode
        response = f"heart__beat11{comfort_level}{operation_mode}\n"
        return web.Response(text=response)

    def _parse_s_value(self, request):
        """Return the shell of the device (None if unknown) and its version."""
        try:
            parts = request.rel_url.query["s"].split("y")
            serial_no = parts[0].split("x")[2]
            version = parts[1]
        except (KeyError, IndexError):
            raise web.HTTPBadRequest() from None

        shell = self._hass.data.get(DOMAIN, {}).get(serial_no)
        if not shell and serial_no not in self._unknown_devices:
            self._unknown_devices.add(serial_no)
            _LOGGER.warning("Received data from unknown device %r", serial_no)
        return shell, version

    async def start_server(self):
        app = web.Application()
        app.add_routes([web.get("/apps/data/blucontrol/", self.blu_home_index)])
        app.add_routes([web.get("/apps/data/blucontrol/control/", self.blu_home_control)])
        runner = web.AppRunner(app, access_log=None)
        await runner.setup()
        site = web.TCPSite(runner, port=self._port)
        try:
            await site.start()
        except OSError as error:
            await runner.cleanup()
            raise ConfigEntryNotReady(
                f"Failed to start HTTP server on port {self._port}: {error}"
            ) from error
        self._hass.data[f"{DOMAIN}_server_runner"] = runner
        _LOGGER.info("Started HTTP server on port %s", self._port)


async def async_setup(hass, config):
    # Home Assistant sets up several devices at the same time.
    hass.data[f"{DOMAIN}_server_lock"] = asyncio.Lock()

    async def async_fetch_data(service: ServiceCall) -> None:
        shells = hass.data.setdefault(DOMAIN, {})

        for shell in shells.values():
            if not shell._server_mode:
                shell._fetch_callback()

    # Register new Service fetch_data
    hass.services.async_register(
        DOMAIN, "fetch_data", async_fetch_data, schema=vol.Schema({})
    )
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up component from a config entry, config_entry contains data from config entry database."""
    serial_no = entry.data[CONF_SERIAL_NO]
    server_mode = entry.options.get(CONF_SERVER_MODE, entry.data.get(CONF_SERVER_MODE, False))
    port = entry.options.get(CONF_LOCAL_SERVER_PORT, entry.data.get(CONF_LOCAL_SERVER_PORT, DEFAULT_LOCAL_SERVER_PORT))

    shell = FreeAirConnectShell(
        hass, serial_no=serial_no, password=entry.data[CONF_PASSWORD], server_mode=server_mode
    )

    if server_mode:
        async with hass.data[f"{DOMAIN}_server_lock"]:
            server = hass.data.get(f"{DOMAIN}_server")
            if not server:
                server = BluHomeConnectServer(hass, port)
                await server.start_server()
                hass.data[f"{DOMAIN}_server"] = server
        if server.port != port:
            _LOGGER.warning(
                "Port %d of device %s is ignored because the local server already "
                "uses port %d. Set the same port for all devices and restart Home "
                "Assistant",
                port,
                serial_no,
                server.port,
            )
    else:
        await hass.async_add_executor_job(shell._fac.fetch)
        entry.async_on_unload(
            async_track_time_interval(
                hass, shell._fetch_callback, timedelta(minutes=10)
            )
        )
        entry.async_on_unload(shell.cancel_refresh)

    hass.data.setdefault(DOMAIN, {})[serial_no] = shell
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    entry.async_on_unload(entry.add_update_listener(_async_options_updated))

    return True


async def _async_options_updated(hass: HomeAssistant, entry: ConfigEntry) -> None:
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry):
    """Unload a config entry."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        shells = hass.data[DOMAIN]
        del shells[entry.data[CONF_SERIAL_NO]]

        # Stop server if no remaining shells need it
        if not any(s._server_mode for s in shells.values()):
            hass.data.pop(f"{DOMAIN}_server", None)
            runner = hass.data.pop(f"{DOMAIN}_server_runner", None)
            if runner:
                await runner.cleanup()
                _LOGGER.info("Stopped HTTP server")

        if len(shells) == 0:
            del hass.data[DOMAIN]

    return unload_ok


class FreeAirConnectShell:
    """Shell object for FreeAir Connect. Stored in hass.data."""

    def __init__(self, hass: HomeAssistant, serial_no: str, password: str, server_mode: bool = False):
        """Initialize the instance."""
        self._hass = hass
        self._serial_no = serial_no
        self._server_mode = server_mode
        self._fac = Connect(serial_no=serial_no, password=password, server_mode=server_mode)
        # Keep a running request from overwriting a command with older data.
        self._lock = threading.Lock()
        self._cancel_refresh = None

    @callback
    def _fetch_callback(self, *_):
        self._hass.add_job(self._fetch)

    def _fetch(self):
        with self._lock:
            self._fac.fetch()
        dispatcher_send(self._hass, UPDATE_SENSORS_SIGNAL)

    def parse(self, encrypted_bytes, timestamp, version, version_fa100):
        data = self._fac.parse(encrypted_bytes, timestamp, version, version_fa100)
        dispatcher_send(self._hass, UPDATE_SENSORS_SIGNAL)
        return data

    def comfort_level(self):
        return self._fac._comfort_level

    def operation_mode(self):
        return self._fac._operation_mode

    async def set_comfort_level(self, value):
        await self._send_command(self._fac.set_comfort_level, value)

    async def set_operation_mode(self, value):
        await self._send_command(self._fac.set_operation_mode, value)

    async def _send_command(self, set_value, value):
        def send():
            with self._lock:
                if not self._server_mode:
                    # The other value may have been changed at the device.
                    self._fac.fetch()
                set_value(value)

        try:
            await self._hass.async_add_executor_job(send)
        except Exception as error:
            raise HomeAssistantError(
                f"Failed to send command to device {self._serial_no}: {error}"
            ) from error

        dispatcher_send(self._hass, UPDATE_SENSORS_SIGNAL)
        if not self._server_mode:
            self.cancel_refresh()
            self._cancel_refresh = async_call_later(self._hass, 60, self._refresh)

    @callback
    def _refresh(self, _now):
        self._cancel_refresh = None
        self._fetch_callback()

    @callback
    def cancel_refresh(self):
        if self._cancel_refresh:
            self._cancel_refresh()
            self._cancel_refresh = None

    @property
    def serial_no(self):
        return self._serial_no

    @property
    def data(self):
        return self._fac.data

    @property
    def error_text(self):
        return self._fac.error_text

    @property
    def device_info(self):
        # The device registry requires hw_version to be a string
        # (non-string values stop working in Home Assistant 2026.12).
        board_version = getattr(self.data, "board_version", None)
        return {
            ATTR_IDENTIFIERS: {(DOMAIN, self.serial_no)},
            ATTR_NAME: f"freeAir {self.serial_no}",
            ATTR_MANUFACTURER: "bluMartin",
            ATTR_MODEL: "freeAir",
            # "entry_type": DeviceEntryType.SERVICE,
            ATTR_SW_VERSION: getattr(self.data, "version", None),
            ATTR_HW_VERSION: str(board_version) if board_version is not None else None,
            ATTR_CONFIGURATION_URL: f"https://freeair-connect.de/?serialnumber={self.serial_no}",
        }

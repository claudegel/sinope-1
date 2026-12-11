"""Provide support for Sinopé GT125 Miwi devices."""

from __future__ import annotations

import asyncio
import logging
import os
from datetime import timedelta
from typing import Any

import requests
import voluptuous as vol

from homeassistant.components.persistent_notification import DOMAIN as PN_DOMAIN
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import IntegrationError
import homeassistant.helpers.config_validation as cv
from homeassistant.helpers import discovery, entity_registry
from homeassistant.const import (
    CONF_USERNAME,
    CONF_PASSWORD,
    CONF_SCAN_INTERVAL,
)
from requests.cookies import RequestsCookieJar

from .const import (
    DOMAIN,
    CONF_NETWORK,
    CONF_NETWORK2,
    ATTR_AUX_CONFIG,
    ATTR_AUX_CYCLE_LENGTH,
    ATTR_AWAY_MODE,
    ATTR_BACKLIGHT,
    ATTR_CYCLE_LENGTH,
    ATTR_DISPLAY_2,
    ATTR_EARLY_START,
    ATTR_FLOOR_MODE,
    ATTR_INTENSITY,
    ATTR_KEYPAD,
    ATTR_LED_OFF,
    ATTR_LED_ON,
    ATTR_MODE,
    ATTR_POWER_MODE,
    ATTR_ROOM_SETPOINT,
    ATTR_ROOM_SETPOINT_MAX,
    ATTR_ROOM_SETPOINT_MIN,
    ATTR_SETPOINT_MODE,
    ATTR_SHED_STATUS,
    ATTR_SHED_PLANNING,
    ATTR_SIGNATURE,
    ATTR_TIME,
    ATTR_TIMER,
    ATTR_TEMP,
    ATTR_WATTAGE_OVERRIDE,
    STARTUP_MESSAGE,
    VERSION,
)
from .helpers import increment_request_counter, init_request_counter, setup_logger

DEFAULT_LOG_MAX_BYTES = 2 * 1024 * 1024
DEFAULT_LOG_BACKUP_COUNT = 3
DEFAULT_LOG_RESET_ON_START = True
LOGGER_NAME = "custom_components.neviweb"

LOG_PATH = os.path.abspath(
    os.path.join(os.path.dirname(__file__), "../../neviweb_log.txt")
)

existing_logger = logging.getLogger(LOGGER_NAME)
level_name = logging.getLevelName(existing_logger.level)

setup_logger(
    name=LOGGER_NAME,
    log_path=LOG_PATH,
    level=level_name,
    max_bytes=DEFAULT_LOG_MAX_BYTES,
    backup_count=DEFAULT_LOG_BACKUP_COUNT,
    reset_on_start=DEFAULT_LOG_RESET_ON_START,
)

_LOGGER = logging.getLogger(__name__)

SCAN_INTERVAL = timedelta(seconds=540)

REQUESTS_TIMEOUT = 30
HOST = "https://neviweb.com"
LOGIN_URL = "{}/api/login".format(HOST)
LOCATIONS_URL = "{}/api/locations?account$id=".format(HOST)
GATEWAY_DEVICE_URL = "{}/api/devices?location$id=".format(HOST)
DEVICE_DATA_URL = "{}/api/device/".format(HOST)
NEVIWEB_LOCATION = "{}/api/location/".format(HOST)

CONFIG_SCHEMA = vol.Schema(
    {
        DOMAIN: vol.Schema(
            {
                vol.Required(CONF_USERNAME): cv.string,
                vol.Required(CONF_PASSWORD): cv.string,
                vol.Optional(CONF_NETWORK): cv.string,
                vol.Optional(CONF_NETWORK2): cv.string,
                vol.Optional(CONF_SCAN_INTERVAL, default=SCAN_INTERVAL): cv.time_period,
            }
        )
    },
    extra=vol.ALLOW_EXTRA,
)


@callback
def migrate_entity_unique_id(hass: HomeAssistant):
    """Migrate int unique_id to str."""
    registry = entity_registry.async_get(hass)
    for entity in list(registry.entities.values()):
        if entity.platform == DOMAIN and isinstance(entity.unique_id, int):
            registry.async_update_entity(
                entity.entity_id, new_unique_id=str(entity.unique_id)
            )
            _LOGGER.debug(f"Migrated unique_id from int to str for {entity.entity_id}")

    # All platforms will wait for this asynchronously, before loading anything.
    hass.data[DOMAIN]["data"].migration_done.set()


def setup(hass: HomeAssistant, hass_config: dict[str, Any]) -> bool:
    """Set up neviweb."""
    _LOGGER.info(STARTUP_MESSAGE)

    hass.data.setdefault(DOMAIN, {})

    # Initialise request counter
    init_request_counter(hass)

    try:
        data = NeviwebData(hass, hass_config[DOMAIN])
        hass.data[DOMAIN]["data"] = data
    except IntegrationError as e:
        # Temporary workaround for sync setup: Avoid verbose traceback in logs. Once async_setup_entry is used,
        # we can remove the try-except as HomeAssistant will correctly handle the raised exception
        _LOGGER.error("Neviweb initialization failed: %s", e)
        return False

    # Migrate entity unique_ids from int -> str.
    hass.add_job(migrate_entity_unique_id, hass)

    global SCAN_INTERVAL
    SCAN_INTERVAL = hass_config[DOMAIN].get(CONF_SCAN_INTERVAL)
    _LOGGER.debug("Setting scan interval to: %s", SCAN_INTERVAL)

    discovery.load_platform(hass, "climate", DOMAIN, {}, hass_config)
    discovery.load_platform(hass, "light", DOMAIN, {}, hass_config)
    discovery.load_platform(hass, "switch", DOMAIN, {}, hass_config)
    discovery.load_platform(hass, "sensor", DOMAIN, {}, hass_config)

    return True


class NeviwebData:
    """Get the latest data and update the states."""

    def __init__(self, hass, config):
        """Init the neviweb data object."""
        # from pyneviweb import NeviwebClient
        username = config.get(CONF_USERNAME)
        password = config.get(CONF_PASSWORD)
        network = config.get(CONF_NETWORK)
        network2 = config.get(CONF_NETWORK2)
        self.neviweb_client = NeviwebClient(hass, username, password, network, network2)

        self.migration_done = asyncio.Event()


# According to HA:
# https://developers.home-assistant.io/docs/en/creating_component_code_review.html
# "All API specific code has to be part of a third party library hosted on PyPi.
# Home Assistant should only interact with objects and not make direct calls to the API."
# So all code below this line should eventually be integrated in a PyPi project.

# from PY_Sinope import pyneviweb


class PyNeviwebError(Exception):
    """Neviweb error class."""


class NeviwebClient:
    """NeviwebClient class."""

    def __init__(
        self, hass, email, password, network, network2, timeout=REQUESTS_TIMEOUT
    ):
        """Initialize the client object."""
        self.hass = hass
        self._email = email
        self._password = password
        self._network_name = network
        self._network_name2 = network2
        self._gateway_id = None
        self._gateway_id2 = None
        self._account = None
        self.gateway_data = []
        self.gateway_data2 = []
        self._headers = None
        self._cookies: RequestsCookieJar | None = None
        self._timeout = timeout
        self.user = None

        self.__post_login_page()
        self.__get_network()
        self.__get_gateway_data()

    def update(self):
        """Retrieve gateway data from Neviweb."""
        self.__get_gateway_data()

    def reconnect(self):
        """Reconnecting to Neviweb."""
        self.__post_login_page()
        self.__get_network()
        self.__get_gateway_data()

    def notify_ha(self, msg: str, title: str = "Neviweb integration " + VERSION):
        """Notify user via HA web frontend."""
        self.hass.services.call(
            PN_DOMAIN,
            "create",
            service_data={
                "title": title,
                "message": msg,
            },
            blocking=False,
        )
        return True

    def __post_login_page(self):
        """Login to Neviweb."""
        increment_request_counter(self.hass)
        data = {
            "username": self._email,
            "password": self._password,
            "interface": "neviweb",
            "stayConnected": 1,
        }
        try:
            raw_res = requests.post(
                LOGIN_URL,
                json=data,
                cookies=self._cookies,
                allow_redirects=False,
                timeout=self._timeout,
            )
        except OSError:
            raise PyNeviwebError("Cannot submit login form")
        if raw_res.status_code != 200:
            _LOGGER.debug("Login status (%s): %s", raw_res.status_code, raw_res.text)
            raise PyNeviwebError("Cannot log in")

        # Update session
        self._cookies = raw_res.cookies
        data = raw_res.json()
        _LOGGER.debug("Login response: %s", data)
        if "error" in data:
            if data["error"]["code"] == "ACCSESSEXC":
                message = (
                    "Too many active sessions. Close all Neviweb "
                    "sessions you have opened on other platform (mobile, browser, "
                    "...), wait a few minutes, then reboot Home Assistant."
                )
                _LOGGER.error(message)
                self.notify_ha(message)
            return False
        else:
            self.user = data["user"]
            self._headers = {"Session-Id": data["session"]}
            self._account = str(data["account"]["id"])
            _LOGGER.debug("Successfully logged in to: %s", self._account)
            return True

    def __get_network(self):
        """Get gateway id associated to the desired network."""
        increment_request_counter(self.hass)
        # Http request
        try:
            raw_res = requests.get(
                LOCATIONS_URL + self._account,
                headers=self._headers,
                cookies=self._cookies,
                timeout=self._timeout,
            )
            networks = raw_res.json()
            _LOGGER.debug("Number of networks found on Neviweb: %s", len(networks))
            _LOGGER.debug("networks: %s", networks)
            if (
                self._network_name is None and self._network_name2 is None
            ):  # Use 1st network found and second if found
                self._gateway_id = networks[0]["id"]
                self._network_name = networks[0]["name"]
                if len(networks) > 1:
                    self._gateway_id2 = networks[1]["id"]
                    self._network_name2 = networks[1]["name"]

            else:
                for network in networks:
                    if self._network_name is not None:
                        if network["name"] == self._network_name:
                            self._gateway_id = network["id"]
                            _LOGGER.debug(
                                "Selecting %s network among: %s",
                                self._network_name,
                                networks,
                            )
                            continue
                        elif (network["name"] == self._network_name.capitalize()) or (
                            network["name"]
                            == self._network_name[0].lower() + self._network_name[1:]
                        ):
                            self._gateway_id = network["id"]
                            _LOGGER.debug(
                                "Please check first letter of your network name, In capital letter or not? Selecting %s network among: %s",
                                self._network_name,
                                networks,
                            )
                            continue
                        else:
                            _LOGGER.debug(
                                "Your network name %s do not correspond to discovered network %s, skipping this one...",
                                self._network_name,
                                network["name"],
                            )
                    if self._network_name2 is not None:
                        if network["name"] == self._network_name2:
                            self._gateway_id2 = network["id"]
                            _LOGGER.debug(
                                "Selecting %s network among: %s",
                                self._network_name2,
                                networks,
                            )
                            continue
                        elif (network["name"] == self._network_name2.capitalize()) or (
                            network["name"]
                            == self._network_name2[0].lower() + self._network_name2[1:]
                        ):
                            self._gateway_id2 = network["id"]
                            _LOGGER.debug(
                                "Please check first letter of your network2 name, In capital letter or not? Selecting %s network among: %s",
                                self._network_name2,
                                networks,
                            )
                            continue
                        else:
                            _LOGGER.debug(
                                "Your network name %s do not correspond to discovered network %s, skipping this one...",
                                self._network_name2,
                                network["name"],
                            )

        except OSError:
            raise PyNeviwebError("Cannot get networks...")
        # Update cookies
        self._cookies.update(raw_res.cookies)
        # Prepare data
        self.gateway_data = raw_res.json()

    def __get_gateway_data(self):
        """Get gateway data."""
        increment_request_counter(self.hass)
        # Check if gateway_id was set
        if self._gateway_id is None and self._gateway_id2 is None:
            _LOGGER.warning(
                "No gateway defined, check your config for networks names..."
            )
            self.notify_ha(
                "All Gateway ID are None. Network selection failed. "
                + "Check that your configuration network names match one of the networks in your Neviweb account. "
                + "Available networks were logged during network selection. Check your log"
            )
        # Http request
        if self._gateway_id is not None:
            try:
                raw_res = requests.get(
                    GATEWAY_DEVICE_URL + str(self._gateway_id),
                    headers=self._headers,
                    cookies=self._cookies,
                    timeout=self._timeout,
                )
                _LOGGER.debug("Received gateway data: %s", raw_res.json())
            except OSError:
                raise PyNeviwebError("Cannot get gateway data")
            # Update cookies
            self._cookies.update(raw_res.cookies)
            # Prepare data
            self.gateway_data = raw_res.json()
            _LOGGER.debug("Gateway_data : %s", self.gateway_data)
        if self._gateway_id2 is not None:
            try:
                raw_res2 = requests.get(
                    GATEWAY_DEVICE_URL + str(self._gateway_id2),
                    headers=self._headers,
                    cookies=self._cookies,
                    timeout=self._timeout,
                )
                _LOGGER.debug("Received gateway data 2: %s", raw_res2.json())
            except OSError:
                raise PyNeviwebError("Cannot get gateway data 2")
            # Prepare data
            self.gateway_data2 = raw_res2.json()
            _LOGGER.debug("Gateway_data2 : %s", self.gateway_data2)
        for device in self.gateway_data:
            data = self.get_device_attributes(device["id"], [ATTR_SIGNATURE])
            if ATTR_SIGNATURE in data:
                device[ATTR_SIGNATURE] = data[ATTR_SIGNATURE]
        # _LOGGER.debug("Received signature data: %s", data)
        if self._gateway_id2 is not None:
            for device in self.gateway_data2:
                data2 = self.get_device_attributes(device["id"], [ATTR_SIGNATURE])
                if ATTR_SIGNATURE in data2:
                    device[ATTR_SIGNATURE] = data2[ATTR_SIGNATURE]
            # _LOGGER.debug("Received signature data: %s", data)

    # _LOGGER.debug("Updated gateway data: %s", self.gateway_data)

    def get_device_attributes(self, device_id, attributes):
        """Get device attributes."""
        increment_request_counter(self.hass)
        # Prepare return
        data = {}
        # Http request
        try:
            raw_res = requests.get(
                DEVICE_DATA_URL
                + str(device_id)
                + "/attribute?attributes="
                + ",".join(attributes),
                headers=self._headers,
                cookies=self._cookies,
                timeout=self._timeout,
            )
        except requests.exceptions.ReadTimeout:
            return {"errorCode": "ReadTimeout"}
        except Exception as e:
            raise PyNeviwebError("Cannot get device attributes", e)
        # Update cookies
        self._cookies.update(raw_res.cookies)
        # Prepare data
        data = raw_res.json()
        if "error" in data:
            if data["error"]["code"] == "USRSESSEXP":
                _LOGGER.error(
                    "Session expired. Set a scan_interval less"
                    + "than 10 minutes, otherwise the session will end."
                )
        return data

    def get_device_status(self, device_id):
        """Get device status for the GT125."""
        increment_request_counter(self.hass)
        # Prepare return
        data = {}
        # Http request
        try:
            raw_res = requests.get(
                DEVICE_DATA_URL + str(device_id) + "/status",
                headers=self._headers,
                cookies=self._cookies,
                timeout=self._timeout,
            )
            _LOGGER.debug("Received GT125 status: %s", raw_res.json())
        except requests.exceptions.ReadTimeout:
            return {"errorCode": "ReadTimeout"}
        except Exception as e:
            raise PyNeviwebError("Cannot get GT125 status", e)
        # Update cookies
        # self._cookies.update(raw_res.cookies)
        # Prepare data
        data = raw_res.json()
        if "error" in data:
            if data["error"]["code"] == "USRSESSEXP":
                _LOGGER.error(
                    "Session expired. Set a scan_interval less"
                    + "than 10 minutes, otherwise the session will end."
                )
                # raise PyNeviweb130Error("Session expired... reconnecting...")
        return data

    def get_neviweb_status(self, location):
        """Get neviweb occupancyMode status."""
        increment_request_counter(self.hass)
        # Prepare return
        data = {}
        # Http request
        try:
            raw_res = requests.get(
                NEVIWEB_LOCATION + str(location) + "/notifications",
                headers=self._headers,
                cookies=self._cookies,
                timeout=self._timeout,
            )
            _LOGGER.debug("Received neviweb status: %s", raw_res.json())
        except requests.exceptions.ReadTimeout:
            return {"errorCode": "ReadTimeout"}
        except Exception as e:
            raise PyNeviwebError("Cannot get neviweb status", e)
        data = raw_res.json()
        if "error" in data:
            if data["error"]["code"] == "USRSESSEXP":
                _LOGGER.error(
                    "Session expired. Set a scan_interval less"
                    + "than 10 minutes, otherwise the session will end."
                )
                # raise PyNeviweb130Error("Session expired... reconnecting...")
        return data

    def get_device_daily_stats(self, device_id):
        """Get device power consumption (in Wh) for the last 30 days."""
        increment_request_counter(self.hass)
        # Prepare return
        data = {}
        # Http request
        try:
            raw_res = requests.get(
                DEVICE_DATA_URL + str(device_id) + "/statistics/30days",
                headers=self._headers,
                cookies=self._cookies,
                timeout=self._timeout,
            )
        except OSError:
            raise PyNeviwebError("Cannot get device daily stats...")
            return None
        # Update cookies
        self._cookies.update(raw_res.cookies)
        # Prepare data
        data = raw_res.json()
        if "values" in data:
            return data["values"]
        else:
            _LOGGER.debug("Daily stat error: %s, device: %s", data, device_id)
            return None

    def get_device_hourly_stats(self, device_id):
        """Get device power consumption (in Wh) for the last 24 hours."""
        increment_request_counter(self.hass)
        # Prepare return
        data = {}
        # Http request
        try:
            raw_res = requests.get(
                DEVICE_DATA_URL + str(device_id) + "/statistics/24hours",
                headers=self._headers,
                cookies=self._cookies,
                timeout=self._timeout,
            )
        except OSError:
            raise PyNeviwebError("Cannot get device hourly stats...")
            return None
        # Update cookies
        self._cookies.update(raw_res.cookies)
        # Prepare data
        data = raw_res.json()
        if "values" in data:
            return data["values"]
        else:
            _LOGGER.debug("Hourly stat error: %s, device: %s", data, device_id)
            return None

    def set_brightness(self, device_id, brightness):
        """Set device brightness."""
        data = {ATTR_INTENSITY: brightness}
        self.set_device_attributes(device_id, data)

    def set_mode(self, device_id, mode):
        """Set device operation mode."""
        data = {ATTR_POWER_MODE: mode}
        self.set_device_attributes(device_id, data)

    def set_setpoint_mode(self, device_id, mode):
        """Set thermostat operation mode."""
        data = {ATTR_SETPOINT_MODE: mode}
        self.set_device_attributes(device_id, data)

    def set_temperature(self, device_id, temperature):
        """Set device temperature."""
        data = {ATTR_ROOM_SETPOINT: temperature}
        self.set_device_attributes(device_id, data)

    def set_keypad_lock(self, device_id, lock):
        """Set device keyboard locked/unlocked."""
        data = {ATTR_KEYPAD: lock}
        _LOGGER.debug("lock.data = %s", data)
        self.set_device_attributes(device_id, data)

    def set_early_start(self, device_id, start):
        """Set device early start heating on / off."""
        data = {ATTR_EARLY_START: start}
        _LOGGER.debug("start.data = %s", data)
        self.set_device_attributes(device_id, data)

    def set_timer(self, device_id, time):
        """Set light and switch device auto, off timer."""
        data = {ATTR_TIMER: time}
        _LOGGER.debug("timer.data = %s", data)
        self.set_device_attributes(device_id, data)

    def set_wattage(self, device_id, watt):
        """Set light and dimmer wattageOverride value."""
        data = {ATTR_WATTAGE_OVERRIDE: watt}
        _LOGGER.debug("wattage.data = %s", data)
        self.set_device_attributes(device_id, data)

    def set_second_display(self, device_id, display):
        """Set device second display for outside temperature or setpoint temperature."""
        data = {ATTR_DISPLAY_2: display}
        _LOGGER.debug("display.data = %s", data)
        self.set_device_attributes(device_id, data)

    def set_time_format(self, device_id, time):
        """Set device time format 12h or 24h."""
        data = {ATTR_TIME: time}
        _LOGGER.debug("time.data = %s", data)
        self.set_device_attributes(device_id, data)

    def set_temperature_format(self, device_id, temp):
        """Set device temperature format: celsius or fahrenheit."""
        data = {ATTR_TEMP: temp}
        _LOGGER.debug("temperature.data = %s", data)
        self.set_device_attributes(device_id, data)

    def set_led_indicator(self, device_id, state, intensity, red, green, blue):
        """Set device led indicator intensity and color for on and off state."""
        if state == 1:
            data = {
                ATTR_LED_ON: {
                    "intensity": intensity,
                    "red": red,
                    "green": green,
                    "blue": blue,
                }
            }
        else:
            data = {
                ATTR_LED_OFF: {
                    "intensity": intensity,
                    "red": red,
                    "green": green,
                    "blue": blue,
                }
            }
        _LOGGER.debug("led.data = %s", data)
        self.set_device_attributes(device_id, data)

    def set_backlight(self, device_id, level):
        """Set backlight intensity when idle."""
        data = {ATTR_BACKLIGHT: level}
        _LOGGER.debug("backlight.data = %s", data)
        self.set_device_attributes(device_id, data)

    def set_mode_away(self, device_id, away):
        """Set light and switch device away mode."""
        data = {ATTR_AWAY_MODE: {"type": "action", "value": {"action": away}}}
        _LOGGER.debug("away_mode.data = %s", data)
        self.set_device_attributes(device_id, data)

    def set_setpoint_min(self, device_id, temp):
        """Set device setpoint minimum temperature."""
        data = {ATTR_ROOM_SETPOINT_MIN: temp}
        _LOGGER.debug("setpointMin.data = %s", data)
        self.set_device_attributes(device_id, data)

    def set_setpoint_max(self, device_id, temp):
        """Set device setpoint maximum temperature."""
        data = {ATTR_ROOM_SETPOINT_MAX: temp}
        _LOGGER.debug("setpointMax.data = %s", data)
        self.set_device_attributes(device_id, data)

    def set_em_heat(self, device_id, heat, cycle, floor):
        """Set floor and low voltage thermostats emergency heating slave/off."""
        if floor:
            data = {ATTR_AUX_CONFIG: heat}
        else:
            if heat == "off":
                data = {ATTR_AUX_CONFIG: heat}
            else:
                data = {ATTR_AUX_CONFIG: heat, ATTR_AUX_CYCLE_LENGTH: cycle}
        _LOGGER.debug("em_heat.data = %s", data)
        self.set_device_attributes(device_id, data)

    def set_cycle_length(self, device_id, length):
        """Set low voltage thermostats main heating cycle."""
        data = {ATTR_CYCLE_LENGTH: length}
        _LOGGER.debug("cycle.data = %s", data)
        self.set_device_attributes(device_id, data)

    def set_aux_cycle_length(self, device_id, output, length):
        """Set low voltage thermostats auxiliary heating output and cycle."""
        data = {ATTR_AUX_CONFIG: output, ATTR_AUX_CYCLE_LENGTH: length}
        _LOGGER.debug("aux_cycle.data = %s", data)
        self.set_device_attributes(device_id, data)

    def set_eco_status(self, device_id, status):
        """Set thermostats eco status on/off."""
        data = {ATTR_SHED_STATUS: {"temperature": status, "power": 0, "optOut": 0}}
        _LOGGER.debug("Eco.data = %s", data)
        self.set_device_attributes(device_id, data)

    def set_switch_eco_status(self, device_id, status):
        """Set switch eco status on/off."""
        data = {ATTR_SHED_PLANNING: status}
        _LOGGER.debug("Eco.data = %s", data)
        self.set_device_attributes(device_id, data)

    def set_air_floor_mode(self, device_id, mode):
        """Set ambiant or floor temperature control for floor thermostats."""
        data = {ATTR_FLOOR_MODE: mode}
        _LOGGER.debug("airFloorMode.data = %s", data)
        self.set_device_attributes(device_id, data)

    def set_device_attributes(self, device_id, data):
        """Set devices attributes."""
        increment_request_counter(self.hass)

        result = 1
        while result < 4:
            try:
                resp = requests.put(
                    DEVICE_DATA_URL + str(device_id) + "/attribute",
                    json=data,
                    headers=self._headers,
                    cookies=self._cookies,
                    timeout=self._timeout,
                )

                _LOGGER.debug("Data = %s", data)
                _LOGGER.debug("Request response = %s", resp.status_code)
                _LOGGER.debug("Json Data received = %s", resp.json())

                if "error" not in resp.json():
                    break

                result += 1
                _LOGGER.debug(
                    "Service error received: %s, resending request %s",
                    resp.json(),
                    result,
                )

            except OSError:
                raise PyNeviwebError(
                    "Cannot set device %s attributes: %s", device_id, data
                )

    def post_neviweb_status(self, device_id, location, mode):
        """Send post requests to Neviweb for global occupancy mode."""
        increment_request_counter(self.hass)
        data = {ATTR_MODE: mode}
        try:
            resp = requests.post(
                NEVIWEB_LOCATION + location + "/mode",
                json=data,
                headers=self._headers,
                cookies=self._cookies,
                timeout=self._timeout,
            )
            #            _LOGGER.debug("Post requests = %s%s%s %s", NEVIWEB_LOCATION, location, "/mode", data)
            _LOGGER.debug("Data = %s", data)
            _LOGGER.debug("Requests response = %s", resp.status_code)
            _LOGGER.debug("Json Data received= %s", resp.json())
        except OSError:
            raise PyNeviwebError("Cannot post Neviweb: %s", data)
        if "error" in resp.json():
            _LOGGER.debug("Service error received: %s", resp.json())

"""API layer for Emmeti Febos HP.

This module is a thin protocol wrapper over the :class:`ConnectionManager`.
It owns no sockets and no retry/backoff logic — that all lives in the
manager. What lives here:

* The well-known set of commands (``@dat``, ``@sta``, ``@inf``, ``@rel``)
  and how to parse each one.
* The high-level read cycle (``async_get_data``) and the relay setter
  (``telnet_set_relay``) used by the coordinator and the switch entity.
* The data dictionary that backs every sensor entity in the integration.

https://github.com/teejay-87/ha-emmeti-feboshp
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, replace
import logging
from time import monotonic

from homeassistant.core import HomeAssistant

from .connection_manager import (
    ConnectionManager,
    ConnectionUnavailableError,
    TelnetCommandError,
    TelnetConnectionError,
)
from .const import DAM1_REGISTERS, GATEWAY_ALARM_KEYS, MANUFACTURER, MODEL, SMART_ALARM_CODE
from .helpers import log_debug
from .room import ATTENUATION_START, COMFORT, COMFORT_START, ROOM_FLAG_KEYS, WINTER, RoomState

# Re-export the exception types so existing callers
# (``coordinator``, ``config_flow``, tests) don't need to change imports.
__all__ = [
    "ConnectionUnavailableError",
    "FebosHPAPI",
    "TelnetCommandError",
    "TelnetConnectionError",
]

_LOGGER = logging.getLogger(__name__)

# Both DAM snapshots can lag behind a successful register write.
ROOM_CHECK_INTERVAL = 2
ROOM_CHECK_ATTEMPTS = 3


@dataclass(frozen=True)
class PendingRoomFlag:
    value: int
    deadline: float


@dataclass(frozen=True)
class PendingRoomTarget:
    """Requested values and earlier values that either DAM group may still echo."""

    expected: RoomState
    previous_comfort: frozenset[int]
    previous_effective: frozenset[int]
    deadline: float


class FebosHPAPI:
    """Protocol-level API for a FebosHP device.

    Connection lifecycle, serialization, retries, and backoff are owned by
    :class:`ConnectionManager`; this class only formats commands and parses
    the device's responses.
    """

    def __init__(self, hass: HomeAssistant, name: str, host: str, port: int) -> None:
        """Initialize the API."""
        self._hass = hass
        self._name = name
        self._host = host
        self._port = port
        self.data: dict[str, int | float | str] = {}

        self.connection_manager = ConnectionManager(host=host, port=port)
        self.hp_lock = asyncio.Lock()
        self.room: RoomState | None = None
        self.schedule: dict[int, int] = {}
        self.dehumidifier_threshold: float | None = None
        self.pending_room_target: PendingRoomTarget | None = None
        self.pending_room_flags: dict[int, PendingRoomFlag] = {}
        self.room_write_generation = 0

        self._init_data_keys()

    # ------------------------------------------------------------------ #
    # Properties used by entities / device registry
    # ------------------------------------------------------------------ #

    @property
    def name(self) -> str:
        """Return the device name."""
        return self._name

    @property
    def host(self) -> str:
        """Return the device host."""
        return self._host

    # ------------------------------------------------------------------ #
    # Public API used by coordinator and switch
    # ------------------------------------------------------------------ #

    async def close(self) -> None:
        """Close the underlying connection (called on integration unload)."""
        await self.connection_manager.close()
        self._update_diagnostic_data()

    async def disconnect(self) -> None:
        """Disconnect without entering terminal state (used by pause)."""
        await self.connection_manager.disconnect()
        self._update_diagnostic_data()

    async def async_get_data(self) -> bool:
        """Read energy, device information, live HP registers and room settings.

        Raises:
            TelnetConnectionError: device unreachable.
            TelnetCommandError: a command failed after retries.
            ConnectionUnavailableError: manager is in backoff.

        """
        log_debug(_LOGGER, "async_get_data", "========== READ CYCLE START ==========")

        try:
            dat = await self._command("@dat")
            self._merge_dat(dat)

            sta = await self._command("@sta")
            self._merge_sta(sta)

            inf = await self._command("@inf")
            self._merge_inf(inf)

            async with self.hp_lock:
                await self.read_hp_data()

            self._update_calculated()
        finally:
            self._update_diagnostic_data()

        log_debug(_LOGGER, "async_get_data", "========== READ CYCLE END (success) ==========")
        return True

    async def read_hp_data(self) -> None:
        """Refresh both register groups while the caller holds hp_lock."""
        try:
            live = await self._command("@DAM 1")
        except (ConnectionUnavailableError, TelnetConnectionError, TelnetCommandError):
            self.room = None
            self.schedule = {}
            self.dehumidifier_threshold = None
            raise
        settings = {}
        try:
            settings = await self.read_room_settings()
            season = self.pending_room_flags.get(WINTER)
            self.room = RoomState.from_registers(
                live, settings, changing_season=season is not None and monotonic() < season.deadline
            )
            self._reconcile_room_target(self.room)
        except (
            ConnectionUnavailableError, TelnetConnectionError, TelnetCommandError, KeyError, ValueError
        ) as err:
            # Older gateways may still provide valid live sensors and switches.
            self.room = None
            log_debug(_LOGGER, "read_hp_data", "Room settings unavailable", error=str(err))
        self._merge_dam1(live)
        self._reconcile_room_flags(live, settings)

    async def read_room_settings(self) -> dict[str, str]:
        """Read DAM 2 under hp_lock. The two clock registers are optional on older firmware."""
        try:
            settings = await self._command("@DAM 2")
        except (ConnectionUnavailableError, TelnetConnectionError, TelnetCommandError):
            self.schedule = {}
            self.dehumidifier_threshold = None
            raise
        try:
            raw_threshold = int(settings["16515"])  # C801, tenths of °C or percent
            self.dehumidifier_threshold = raw_threshold / 10 if 50 <= raw_threshold <= 900 else None
        except (KeyError, ValueError):
            self.dehumidifier_threshold = None
        self.schedule = {}
        try:
            start = int(settings[str(COMFORT_START)])
            end = int(settings[str(ATTENUATION_START)])
        except (KeyError, ValueError):
            return settings
        if 0 <= start <= end < 1440:
            self.schedule = {COMFORT_START: start, ATTENUATION_START: end}
        return settings

    async def set_room_flag(self, address: int, value: int) -> bool:
        """Keep an accepted flag visible to both climate and switch entities until readback."""
        if not await self.set_hp_register(address, value):
            return False
        self.data[ROOM_FLAG_KEYS[address]] = value
        self.pending_room_flags[address] = PendingRoomFlag(
            value, monotonic() + ROOM_CHECK_INTERVAL * ROOM_CHECK_ATTEMPTS
        )
        self.room_write_generation += 1
        return True

    def _reconcile_room_flags(self, live: dict[str, str], settings: dict[str, str]) -> None:
        for address, pending in list(self.pending_room_flags.items()):
            try:
                value = int(live[str(address)])
                settings_value = int(settings.get(str(WINTER), value)) if address == WINTER else value
            except (KeyError, ValueError):
                value = settings_value = None
            if value in (0, 1):
                # Some gateways repeat the season in DAM 2. Wait for both snapshots.
                if value == settings_value == pending.value:
                    del self.pending_room_flags[address]
                    continue
                if monotonic() >= pending.deadline:
                    _LOGGER.warning(
                        "Register %d did not confirm %d (live=%d, settings=%s). Using live value.",
                        address, pending.value, value, settings_value,
                    )
                    del self.pending_room_flags[address]
                    continue
            self.data[ROOM_FLAG_KEYS[address]] = pending.value

    @property
    def room_for_control(self) -> RoomState | None:
        """Keep the requested dial and offset stable while the two snapshots catch up."""
        pending = self.pending_room_target
        if self.room is None or pending is None:
            return self.room
        return replace(
            self.room, comfort=pending.expected.comfort, effective=pending.expected.effective
        )

    async def set_room_comfort(self, room: RoomState, comfort: int) -> bool:
        """Write once under hp_lock. Subsequent reads confirm both targets."""
        if comfort == room.comfort:
            return True
        if not await self.set_hp_register(COMFORT, comfort):
            return False
        previous = self.pending_room_target
        previous_comfort = previous.previous_comfort if previous else frozenset()
        previous_effective = previous.previous_effective if previous else frozenset()
        self.pending_room_target = PendingRoomTarget(
            expected=replace(
                room, comfort=comfort, effective=comfort + (room.effective - room.comfort)
            ),
            previous_comfort=previous_comfort | {room.comfort},
            previous_effective=previous_effective | {room.effective},
            deadline=monotonic() + ROOM_CHECK_INTERVAL * ROOM_CHECK_ATTEMPTS,
        )
        self.room_write_generation += 1
        return True

    def _reconcile_room_target(self, room: RoomState) -> None:
        pending = self.pending_room_target
        if pending is None:
            return
        expected = pending.expected
        mode_changed = (room.power, room.winter, room.night, room.attenuation) != (
            expected.power, expected.winter, expected.night, expected.attenuation
        )
        confirmed = room.comfort == expected.comfort and room.effective == expected.effective
        # Only hide known stale values. A schedule boundary or external adjustment
        # can produce a new reading even before the requested pair is visible.
        new_reading = (
            (room.comfort != expected.comfort and room.comfort not in pending.previous_comfort) or
            (room.effective != expected.effective and room.effective not in pending.previous_effective)
        )
        if confirmed or mode_changed or new_reading:
            self.pending_room_target = None
        elif monotonic() >= pending.deadline:
            _LOGGER.warning(
                "Room target was not confirmed: requested comfort/effective %.1f/%.1f °C, "
                "reported %.1f/%.1f °C. Using reported values.",
                expected.comfort / 10, expected.effective / 10, room.comfort / 10, room.effective / 10,
            )
            self.pending_room_target = None

    async def telnet_set_relay(self, state: str) -> bool:
        """Set the device relay to ``"on"`` or ``"off"``.

        Returns True if the device confirms the requested state, False
        otherwise. Never raises — caller wants a boolean for the UI.
        """
        if state.lower() == "on":
            to_state = 1
        elif state.lower() == "off":
            to_state = 0
        else:
            return False

        try:
            log_debug(
                _LOGGER,
                "telnet_set_relay",
                "Sending relay command",
                to_state=to_state,
            )
            await self._command(f"@rel 0 {to_state}")
            rel_parsed = await self._command("@rel")
            out_mode = int(rel_parsed["rel"])
        except (TelnetConnectionError, TelnetCommandError, ConnectionUnavailableError) as err:
            log_debug(_LOGGER, "telnet_set_relay", "Relay command failed", error=str(err))
            self._update_diagnostic_data()
            return False
        except (ValueError, KeyError) as err:
            # Malformed / unexpected response — fail the service call rather
            # than crash the caller.
            log_debug(_LOGGER, "telnet_set_relay", "Relay response malformed", error=str(err))
            self._update_diagnostic_data()
            return False

        success = out_mode == to_state
        if success:
            # Refresh relay_state immediately to avoid waiting for the next poll.
            self.data["relay_state"] = out_mode
        log_debug(
            _LOGGER,
            "telnet_set_relay",
            "Set relay result",
            to_state=to_state,
            actual=out_mode,
            success=success,
        )
        self._update_diagnostic_data()
        return success

    # ------------------------------------------------------------------ #
    # Internal: command + parse
    # ------------------------------------------------------------------ #

    async def _command(self, cmd: str) -> dict[str, str]:
        """Send ``cmd`` and parse its response into a key/value dict.

        Raises:
            TelnetConnectionError, TelnetCommandError, ConnectionUnavailableError:
                propagated from the manager.
            TelnetCommandError: when the response cannot be parsed.

        """
        raw = await self.connection_manager.execute(cmd)
        try:
            return self._parse(cmd, raw)
        except (ValueError, IndexError) as err:
            log_debug(
                _LOGGER,
                "_command",
                "Failed to parse response",
                cmd=cmd,
                error=str(err),
            )
            raise TelnetCommandError(cmd, f"parse_error: {err}") from err

    @staticmethod
    def _parse(cmd: str, raw: str) -> dict[str, str]:
        """Parse a raw device response into a dict.

        The device emits one record per line. Format depends on the command:

        * ``@dat`` / ``@sta``: ``index;key;value;...`` — semicolon-separated
        * ``@inf`` / ``@rel`` / ``@hwr``: ``key=value`` — equals-separated

        The response ends with a line containing ``RESPONSE_SEPARATOR``
        (preceded by a blank line). The first line is often the echoed
        command, but sometimes a stray line-feed precedes it.
        """
        cmd_main = cmd[0:4].lower()
        lines = raw.splitlines()
        if cmd_main == "@reg" and any(line.strip().lower() == "command error" for line in lines):
            raise ValueError("Gateway rejected the register command")

        # First useful line index — skip the echoed command, or one extra if
        # the device prepended a LF.
        first_line = lines[0].lower().strip() if lines else ""
        if first_line in ("@dat", "@sta", "@inf", "@rel", "@hwr") or first_line.startswith("@dam"):
            lines_start = 1
        else:
            lines_start = 2

        # Last two lines are the blank line and the separator marker.
        lines_end = -2

        output: dict[str, str] = {}
        for line in lines[lines_start:lines_end]:
            if cmd_main in ("@inf", "@rel", "@hwr"):
                key, value = line.split("=")
            else:
                key, value = line.split(";")[1:3]
            output[key.lower().replace(" ", "_")] = value.strip()
        return output

    # ------------------------------------------------------------------ #
    # Internal: data merging
    # ------------------------------------------------------------------ #

    def _merge_dat(self, parsed: dict[str, str]) -> None:
        """Merge a parsed ``@dat`` response into ``self.data``."""
        # Only report alarms present in the current gateway snapshot.
        for key in (*GATEWAY_ALARM_KEYS, SMART_ALARM_CODE):
            self.data.pop(key, None)
        for key, value in parsed.items():
            try:
                if key == SMART_ALARM_CODE or key in GATEWAY_ALARM_KEYS:
                    alarm = int(value)
                    if alarm in (0, 1) or (key == SMART_ALARM_CODE and alarm >= 0):
                        self.data[key] = alarm
                elif "energy" in key or "power" in key:
                    self.data[key] = round(float(value), 2)
                elif key == "utc_time":
                    continue
                else:
                    self.data[key] = int(value)
            except ValueError:
                log_debug(
                    _LOGGER,
                    "_merge_dat",
                    "Value could not be parsed",
                    key=key,
                    value=value,
                )

    def _merge_sta(self, parsed: dict[str, str]) -> None:
        """Merge a parsed ``@sta`` response into ``self.data``."""
        for key, value in parsed.items():
            try:
                self.data[key] = round(float(value), 2)
            except ValueError:
                log_debug(
                    _LOGGER,
                    "_merge_sta",
                    "Value could not be parsed",
                    key=key,
                    value=value,
                )

    def _merge_inf(self, parsed: dict[str, str]) -> None:
        """Merge a parsed ``@inf`` response into ``self.data``."""
        for key, value in parsed.items():
            self.data[key] = str(value)

    def _merge_dam1(self, parsed: dict[str, str]) -> None:
        """Merge a parsed ``@DAM 1`` response into ``self.data``.

        The DAM response has lines like: ``idx;address;value;extra``
        After parsing, keys are the address strings, values are raw strings.
        We map addresses to named keys using DAM1_REGISTERS and apply scaling.
        """
        # Build address->key+scale lookup
        addr_map: dict[str, tuple[str, int | None]] = {
            str(addr): (key, scale) for addr, key, scale in DAM1_REGISTERS
        }
        for addr_str, raw_value in parsed.items():
            mapping = addr_map.get(addr_str)
            if mapping is None:
                continue
            key, scale = mapping
            try:
                int_val = int(raw_value)
                if scale:
                    self.data[key] = round(int_val / scale, 2)
                else:
                    self.data[key] = int_val
            except ValueError:
                log_debug(
                    _LOGGER,
                    "_merge_dam1",
                    "DAM1 value could not be parsed",
                    address=addr_str,
                    value=raw_value,
                )

    async def set_hp_register(self, address: int, value: int) -> bool:
        """Write a single Modbus register via ``@REG 1 <addr> <value> 1``.

        Returns True on success, False on failure.
        """
        try:
            await self._command(f"@REG 1 {address} {value} 1")
            return True
        except (TelnetConnectionError, TelnetCommandError, ConnectionUnavailableError) as err:
            log_debug(
                _LOGGER,
                "set_hp_register",
                "Register write failed",
                address=address,
                value=value,
                error=str(err),
            )
            return False

    def _update_calculated(self) -> None:
        """Recompute derived sensors (self-consumption, software version)."""
        self.data["swver"] = f"{self.data['fwtop']} / {self.data['fwbtm']}"

        self.data["self_consumed_power"] = round(
            float(self.data["produced_power"]) - float(self.data["sold_power"]),
            2,
        )
        self.data["self_consumed_energy"] = round(
            float(self.data["produced_energy"]) - float(self.data["sold_energy"]),
            2,
        )
        for tariff in ("f1", "f2", "f3"):
            self.data[f"self_consumed_energy_{tariff}"] = round(
                float(self.data[f"produced_energy_{tariff}"])
                - float(self.data[f"sold_energy_{tariff}"]),
                2,
            )

    def _update_diagnostic_data(self) -> None:
        """Copy current ConnectionManager metrics into ``self.data``.

        Sensors read straight from ``api.data``, so exposing diagnostics is
        as simple as making sure every metric we want visible lives there
        under the ``cm_`` prefix.
        """
        snapshot = self.connection_manager.metrics_snapshot()
        for key, value in snapshot.items():
            self.data[f"cm_{key}"] = value

    # ------------------------------------------------------------------ #
    # Initialization
    # ------------------------------------------------------------------ #

    def _init_data_keys(self) -> None:
        """Seed ``self.data`` so entities can be created before the first poll."""
        # Power & energy sensors are seeded to 1 (not 0) so that the existing
        # sensor.py guard ``if coordinator.api.data[key] is not None`` accepts
        # them at platform setup time. The first real poll overwrites these.
        numeric_keys = (
            "produced_power",
            "consumed_power",
            "self_consumed_power",
            "bought_power",
            "sold_power",
            "daily_peak",
            "monthly_peak",
            "produced_energy",
            "produced_energy_f1",
            "produced_energy_f2",
            "produced_energy_f3",
            "consumed_energy",
            "consumed_energy_f1",
            "consumed_energy_f2",
            "consumed_energy_f3",
            "self_consumed_energy",
            "self_consumed_energy_f1",
            "self_consumed_energy_f2",
            "self_consumed_energy_f3",
            "bought_energy",
            "bought_energy_f1",
            "bought_energy_f2",
            "bought_energy_f3",
            "sold_energy",
            "sold_energy_f1",
            "sold_energy_f2",
            "sold_energy_f3",
            "relay_state",
            "pwm_mode",
            "pr_ssv",
            "rel_ssv",
            "rel_mode",
            "rel_warning",
            "rcap",
        )
        for key in numeric_keys:
            self.data[key] = 1

        string_keys = (
            "utc_time",
            "fwtop",
            "fwbtm",
            "sn",
            "hwver",
            "btver",
            "hw_wifi",
            "s2w_app_version",
            "s2w_geps_version",
            "s2w_wlan_version",
        )
        for key in string_keys:
            self.data[key] = ""

        self.data["manufact"] = MANUFACTURER
        self.data["model"] = MODEL

        # Seed HP (DAM 1) keys
        for _addr, key, _scale in DAM1_REGISTERS:
            self.data[key] = 0

        # Initial diagnostic snapshot so sensors created at startup have values.
        self._update_diagnostic_data()

"""Verify schedule writes against the same gateway framing used in normal polls."""

from datetime import time
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, MagicMock, patch

from homeassistant.exceptions import HomeAssistantError, ServiceValidationError

from custom_components.emmeti_feboshp.api import FebosHPAPI
from custom_components.emmeti_feboshp.coordinator import FebosHPCoordinator
from custom_components.emmeti_feboshp.room import ATTENUATION_START, COMFORT_START
from custom_components.emmeti_feboshp.sensor import FebosHPDehumidifierThreshold
from custom_components.emmeti_feboshp.time import async_setup_entry


class ScheduleTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        entry = MagicMock()
        self.coordinator = entry.runtime_data.coordinator
        self.coordinator.is_paused = False
        self.coordinator.last_update_success = True
        for name in ("_read_schedule", "_write_schedule_time", "async_set_schedule"):
            setattr(self.coordinator, name, getattr(FebosHPCoordinator, name).__get__(self.coordinator))
        self.api = self.coordinator.api = FebosHPAPI(MagicMock(), "FEBOS", "example.invalid", 5001)
        self.api.connection_manager.execute = AsyncMock(side_effect=self.reply)
        self.settings = {COMFORT_START: 480, ATTENUATION_START: 1200, 16515: 550}
        self.writes = []
        self.reject = self.ignore = None
        self.threshold = FebosHPDehumidifierThreshold(self.coordinator)
        entities = []
        await async_setup_entry(MagicMock(), entry, entities.extend)
        self.comfort, self.setback = entities

    async def reply(self, cmd):
        if cmd.startswith("@REG "):
            _, opcode, address, value, size = cmd.split()
            self.assertEqual((opcode, size), ("1", "1"))
            address, value = int(address), int(value)
            self.writes.append((address, value))
            if address == self.reject:
                return f"{cmd}\r\ncommand error\r\n\r\nready..."
            if address != self.ignore:
                self.settings[address] = value
                self.assertLess(self.settings[COMFORT_START], self.settings[ATTENUATION_START])
        values = self.settings if cmd == "@DAM 2" else {}
        rows = [f"{i};{key};{value};0" for i, (key, value) in enumerate(values.items())]
        return "\r\n".join([cmd, *rows, "", "ready..."])

    async def test_poll_discovers_times_and_refreshes_external_changes_without_writes(self):
        await self.api.async_get_data()
        self.assertEqual((self.comfort.native_value, self.setback.native_value), (time(8), time(20)))
        self.assertTrue(self.comfort.available)
        self.settings[COMFORT_START] = 0
        self.settings[ATTENUATION_START] = 1439
        await self.api.async_get_data()
        self.assertEqual((self.comfort.native_value, self.setback.native_value), (time(0), time(23, 59)))
        self.assertEqual(self.writes, [])
        self.assertEqual(self.api.connection_manager.execute.await_count, 10)

    async def test_move_disjoint_window_in_either_direction(self):
        await self.coordinator.async_set_schedule(time(21), time(23))
        await self.coordinator.async_set_schedule(time(5), time(7))
        self.assertEqual(self.writes, [
            (ATTENUATION_START, 1380), (COMFORT_START, 1260),
            (COMFORT_START, 300), (ATTENUATION_START, 420),
        ])

    async def test_single_edit_uses_actual_other_boundary(self):
        await self.api.async_get_data()
        self.settings[ATTENUATION_START] = 600
        with self.assertRaises(ServiceValidationError):
            await self.comfort.async_set_value(time(11))
        with self.assertRaises(ServiceValidationError):
            await self.setback.async_set_value(time(10, 0, 5))
        await self.setback.async_set_value(time(10))
        self.assertEqual(self.writes, [])
        await self.comfort.async_set_value(time(9, 15))
        self.assertEqual(self.writes, [(COMFORT_START, 555)])

    async def test_rejected_second_write_preserves_first_confirmed_time(self):
        self.reject = COMFORT_START
        with self.assertRaises(HomeAssistantError):
            await self.coordinator.async_set_schedule(time(21), time(23))
        self.assertEqual((self.comfort.native_value, self.setback.native_value), (time(8), time(23)))

    async def test_unconfirmed_first_write_stops_the_pair(self):
        self.ignore = ATTENUATION_START
        with patch("custom_components.emmeti_feboshp.coordinator.asyncio.sleep", new=AsyncMock()):
            with self.assertRaises(HomeAssistantError):
                await self.coordinator.async_set_schedule(time(21), time(23))
        self.assertEqual(self.writes, [(ATTENUATION_START, 1380)])
        self.assertEqual(self.setback.native_value, time(20))

    async def test_paused_or_incomplete_schedule(self):
        self.coordinator.is_paused = True
        with self.assertRaises(HomeAssistantError):
            await self.comfort.async_set_value(time(9))
        self.api.connection_manager.execute.assert_not_awaited()
        self.coordinator.is_paused = False
        del self.settings[ATTENUATION_START]
        with self.assertRaises(HomeAssistantError):
            await self.comfort.async_set_value(time(9))
        self.assertFalse(self.comfort.available)
        self.assertEqual(self.writes, [])

    async def test_c801_is_independent_of_schedule_and_room_validity(self):
        del self.settings[COMFORT_START]
        for raw, value, unit in ((180, 18, "°C"), (550, 55, "%"), (300, 30, None), (999, None, None)):
            self.settings[16515] = raw
            await self.api.async_get_data()
            self.assertEqual((self.threshold.native_value, self.threshold.native_unit_of_measurement),
                             (value, unit))
            self.assertEqual(self.threshold.available, value is not None)
            self.assertFalse(self.setback.available)
        self.assertEqual(self.writes, [])

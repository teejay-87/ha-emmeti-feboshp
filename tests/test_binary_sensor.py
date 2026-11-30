"""Check FEBOS alarm entities against wire-format @dat replies."""

from unittest import IsolatedAsyncioTestCase
from unittest.mock import MagicMock

from custom_components.emmeti_feboshp.api import FebosHPAPI
from custom_components.emmeti_feboshp.binary_sensor import async_setup_entry


class AlarmTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        entry = MagicMock()
        self.coordinator = entry.runtime_data.coordinator
        self.coordinator.last_update_success = True
        self.coordinator.is_paused = False
        self.api = self.coordinator.api = FebosHPAPI(MagicMock(), "FEBOS", "example.invalid", 5001)
        entities = []
        await async_setup_entry(MagicMock(), entry, entities.extend)
        self.alarms = {entity.translation_key: entity for entity in entities}
        self.assertEqual(len(self.alarms), 14)

    def receive(self, fields):
        rows = [f"{i};{key};{value};0" for i, (key, value) in enumerate(fields.items())]
        raw = "\r\n".join(["@dat", *rows, "", "ready...", ""])
        self.api._merge_dat(self.api._parse("@dat", raw))

    def test_heat_pump_bits_and_summary(self):
        keys = (
            "hp_alarm_communication", "hp_alarm_outdoor_probe", "hp_alarm_water_inlet_probe",
            "hp_alarm_water_outlet_probe", "hp_alarm_dhw_return_probe", "hp_alarm_heat_pump",
            "hp_alarm_crono_temperature", "hp_alarm_crono_humidity", "hp_alarm_water_too_cold",
            "hp_alarm_water_too_hot",
        )
        for mask in (0, *(1 << bit for bit in range(10)), 0b1000010101, 1 << 10, 0):
            with self.subTest(mask=mask):
                self.receive({"SMART Alarm Code": mask})
                self.assertEqual(self.alarms["hp_alarm_active"].is_on, mask != 0)
                for bit, key in enumerate(keys):
                    self.assertTrue(self.alarms[key].available)
                    self.assertEqual(self.alarms[key].is_on, bool(mask & (1 << bit)))

    def test_independent_fields_and_recovery(self):
        self.assertFalse(any(sensor.available for sensor in self.alarms.values()))
        self.receive({"Alarm 1": 1, "Alarm 2": 0, "Power Alarm": 1, "SMART Alarm Code": 0})
        self.assertTrue(self.alarms["alarm_1"].is_on)
        self.assertFalse(self.alarms["alarm_2"].is_on)
        self.assertTrue(self.alarms["power_alarm"].is_on)
        for bad in ("invalid", "-1", "1.5"):
            self.receive({"Alarm 1": 2, "Alarm 2": 1, "SMART Alarm Code": bad})
            for key in ("alarm_1", "power_alarm", "hp_alarm_active", "hp_alarm_water_too_hot"):
                self.assertFalse(self.alarms[key].available)
                self.assertIsNone(self.alarms[key].is_on)
            self.assertTrue(self.alarms["alarm_2"].available)
        self.receive({"Alarm 1": 0, "Power Alarm": 0})
        self.assertFalse(self.alarms["hp_alarm_active"].available)
        self.assertTrue(self.alarms["power_alarm"].available)
        self.assertFalse(self.alarms["power_alarm"].is_on)
        self.coordinator.is_paused = True
        self.assertFalse(self.alarms["power_alarm"].available)
        self.coordinator.is_paused = False
        self.coordinator.last_update_success = False
        self.assertFalse(self.alarms["power_alarm"].available)

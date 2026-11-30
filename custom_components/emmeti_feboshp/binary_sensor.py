"""Read-only FEBOS gateway and heat pump alarms."""

from homeassistant.components.binary_sensor import BinarySensorDeviceClass, BinarySensorEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from . import FebosHPConfigEntry
from .const import DOMAIN, GATEWAY_ALARM_KEYS, SMART_ALARM_CODE
from .coordinator import FebosHPCoordinator

# Bit positions in the SMART Alarm Code field of @dat.
HP_ALARM_BITS = {
    "hp_alarm_communication": 0,
    "hp_alarm_outdoor_probe": 1,
    "hp_alarm_water_inlet_probe": 2,
    "hp_alarm_water_outlet_probe": 3,
    "hp_alarm_dhw_return_probe": 4,
    "hp_alarm_heat_pump": 5,
    "hp_alarm_crono_temperature": 6,
    "hp_alarm_crono_humidity": 7,
    "hp_alarm_water_too_cold": 8,
    "hp_alarm_water_too_hot": 9,
}


async def async_setup_entry(
    hass: HomeAssistant, entry: FebosHPConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    """Register the alarms even if the first reading is incomplete."""
    coordinator = entry.runtime_data.coordinator
    alarms = [FebosHPAlarm(coordinator, key, key) for key in GATEWAY_ALARM_KEYS]
    alarms.append(FebosHPAlarm(coordinator, "hp_alarm_active", SMART_ALARM_CODE))
    alarms.extend(
        FebosHPAlarm(coordinator, key, SMART_ALARM_CODE, bit) for key, bit in HP_ALARM_BITS.items()
    )
    async_add_entities(alarms)


class FebosHPAlarm(CoordinatorEntity[FebosHPCoordinator], BinarySensorEntity):
    """An alarm flag, or a single bit of the heat pump alarm code."""

    _attr_has_entity_name = True
    _attr_device_class = BinarySensorDeviceClass.PROBLEM
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(
        self, coordinator: FebosHPCoordinator, key: str, source: str, bit: int | None = None
    ) -> None:
        super().__init__(coordinator)
        self._source = source
        self._bit = bit
        serial = str(coordinator.api.data["sn"])
        self._attr_translation_key = key
        self._attr_unique_id = f"{DOMAIN}_{serial}_{key}"
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, serial)})

    @property
    def available(self) -> bool:
        """Require a current alarm reading and an active coordinator."""
        return super().available and not self.coordinator.is_paused and self.is_on is not None

    @property
    def is_on(self) -> bool | None:
        """Decode the flag from the latest @dat snapshot."""
        value = self.coordinator.api.data.get(self._source)
        if not isinstance(value, int):
            return None
        if self._bit is None:
            return bool(value)
        return bool(value & (1 << self._bit))

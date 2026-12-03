"""Editable start times for the daily FEBOS room schedule."""

from datetime import time

from homeassistant.components.time import TimeEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from . import FebosHPConfigEntry
from .const import DOMAIN
from .coordinator import FebosHPCoordinator
from .room import ATTENUATION_START, COMFORT_START


async def async_setup_entry(
    hass: HomeAssistant, entry: FebosHPConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    coordinator = entry.runtime_data.coordinator
    async_add_entities([
        FebosHPScheduleTime(coordinator, "comfort_start", COMFORT_START),
        FebosHPScheduleTime(coordinator, "attenuation_start", ATTENUATION_START),
    ])


class FebosHPScheduleTime(CoordinatorEntity[FebosHPCoordinator], TimeEntity):
    """One local wall-clock boundary in the heat pump's own daily program."""

    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, coordinator: FebosHPCoordinator, key: str, address: int) -> None:
        super().__init__(coordinator)
        serial = str(coordinator.api.data["sn"])
        self._address = address
        self._attr_translation_key = key
        self._attr_unique_id = f"{DOMAIN}_{serial}_{key}"
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, serial)})

    @property
    def native_value(self) -> time | None:
        minutes = self.coordinator.api.schedule.get(self._address)
        return None if minutes is None else time(*divmod(minutes, 60))

    @property
    def available(self) -> bool:
        return super().available and not self.coordinator.is_paused and self.native_value is not None

    async def async_set_value(self, value: time) -> None:
        if self._address == COMFORT_START:
            await self.coordinator.async_set_schedule(comfort_start=value)
        else:
            await self.coordinator.async_set_schedule(attenuation_start=value)

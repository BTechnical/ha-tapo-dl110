"""Sensor platform for Tapo DL110."""

from __future__ import annotations

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import PERCENTAGE, EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .api import DeviceInfo
from .const import DOMAIN
from .coordinator import Dl100Coordinator
from .entity import Dl100Entity


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up DL110 battery sensor entity."""
    data = hass.data[DOMAIN][entry.entry_id]
    coordinator: Dl100Coordinator = data["coordinator"]
    async_add_entities([Dl100BatterySensor(entry, coordinator)])


class Dl100BatterySensor(Dl100Entity, SensorEntity):
    """Battery level sensor for a Tapo DL110 lock."""

    # No name or translation key: with the battery device class and a device,
    # Home Assistant names it "<lock name> Battery" and picks a level icon.
    _attr_native_unit_of_measurement = PERCENTAGE
    _attr_device_class = SensorDeviceClass.BATTERY
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, entry: ConfigEntry, coordinator: Dl100Coordinator) -> None:
        super().__init__(entry, coordinator)
        self._attr_unique_id = f"{entry.entry_id}_battery"

    @property
    def native_value(self) -> int | None:
        info: DeviceInfo | None = self.coordinator.data
        if info is None:
            return None
        return info.battery_percentage

    @property
    def extra_state_attributes(self) -> dict[str, object]:
        info: DeviceInfo | None = self.coordinator.data
        if info is None:
            attrs: dict[str, object] = {
                "connectivity": (
                    "online" if self.coordinator.last_update_success else "offline"
                )
            }
            if self.coordinator.api.last_connect_error:
                attrs["last_connect_error"] = self.coordinator.api.last_connect_error
            if self.coordinator.api.last_success_at:
                attrs["last_success_at"] = self.coordinator.api.last_success_at
            return attrs
        attrs = {
            "at_low_battery": info.at_low_battery,
            "connectivity": (
                "online" if self.coordinator.last_update_success else "offline"
            ),
        }
        if self.coordinator.api.last_connect_error:
            attrs["last_connect_error"] = self.coordinator.api.last_connect_error
        if self.coordinator.api.last_success_at:
            attrs["last_success_at"] = self.coordinator.api.last_success_at
        return attrs

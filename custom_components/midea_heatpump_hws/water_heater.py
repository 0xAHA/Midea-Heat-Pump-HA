"""Support for Midea water heater units via config entry."""
import logging
from typing import Any

from homeassistant.components.water_heater import (
    WaterHeaterEntity,
    WaterHeaterEntityFeature,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    ATTR_TEMPERATURE,
    CONF_NAME,
    UnitOfTemperature,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.restore_state import RestoreEntity
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util.unit_conversion import TemperatureConverter

from .const import (
    connection_id,
    connection_label,
    DOMAIN,
    CONF_MODBUS_UNIT,
    CONF_TARGET_TEMP,
    CONF_ENABLE_ADDITIONAL_SENSORS,
)
from .coordinator import MideaModbusCoordinator

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Midea water heater from config entry."""
    coordinator = hass.data[DOMAIN][config_entry.entry_id]["coordinator"]
    config = hass.data[DOMAIN][config_entry.entry_id]["config"]
    options = config_entry.options

    # Create water heater entity
    water_heater = MideaWaterHeater(
        coordinator,
        config,
        options,
        config_entry.entry_id
    )
    async_add_entities([water_heater])


class MideaWaterHeater(CoordinatorEntity, WaterHeaterEntity, RestoreEntity):
    """Representation of a Midea water heater via config entry."""

    def __init__(
        self,
        coordinator: MideaModbusCoordinator,
        config: dict,
        options: dict,
        entry_id: str
    ) -> None:
        """Initialize the Midea water heater."""
        super().__init__(coordinator)
        self._config = config
        self._options = options
        self._entry_id = entry_id
        
        # Entity attributes - include host in name to make it unique across multiple instances
        base_name = config.get(CONF_NAME, "Midea Heat Pump")
        host = connection_label(config)
        
        # Create unique entity name by including host
        self._attr_name = f"{base_name} ({host})"
        
        # Unique ID ensures registry uniqueness
        self._attr_unique_id = f"midea_{connection_id(config)}_{config[CONF_MODBUS_UNIT]}"
        
        self._attr_supported_features = (
            WaterHeaterEntityFeature.TARGET_TEMPERATURE |
            WaterHeaterEntityFeature.OPERATION_MODE
        )

        # Temperature settings - mode specific
        self._target_temperature = config.get(CONF_TARGET_TEMP, 65)
        
        # Store mode-specific limits (lowercase mode names!)
        self._mode_limits = {
            "eco": {
                "min": config.get("eco_min_temp", 60),
                "max": config.get("eco_max_temp", 65)
            },
            "performance": {
                "min": config.get("performance_min_temp", 60),
                "max": config.get("performance_max_temp", 70)
            },
            "electric": {
                "min": config.get("electric_min_temp", 60),
                "max": config.get("electric_max_temp", 70)
            },
            "off": {
                "min": 40,
                "max": 75
            }
        }

        # Optional sensors
        self._enable_additional_sensors = options.get(
            CONF_ENABLE_ADDITIONAL_SENSORS,
            config.get(CONF_ENABLE_ADDITIONAL_SENSORS, True)
        )

        # Operation list (lowercase!)
        self._operation_list = ["off", "eco", "performance", "electric"]

    @property
    def device_info(self):
        """Return device info to link this water heater to the main device."""
        return {
            "identifiers": {(DOMAIN, f"{connection_id(self._config)}_{self._config[CONF_MODBUS_UNIT]}")},
            "name": f"Midea Heat Pump ({connection_label(self._config)})",
            "manufacturer": "Midea",
            "model": "Heat Pump Water Heater",
        }
    
    @property
    def target_temperature_step(self):
        """Return the supported step of target temperature."""
        # Setpoints are normally whole °C. A 1°F step can round back to the
        # same °C value and get stuck, so step by 2°F (about 1°C).
        if self.hass.config.units.temperature_unit == UnitOfTemperature.FAHRENHEIT:
            return 2.0
        return 1.0
    
    @property
    def native_temperature_unit(self):
        """Return the unit the heat pump reports, Home Assistant converts it."""
        return UnitOfTemperature.CELSIUS

    def _to_system_unit(self, value):
        """Convert a °C value to the unit system Home Assistant is set to."""
        unit = self.hass.config.units.temperature_unit
        if value is None or unit == UnitOfTemperature.CELSIUS:
            return value
        return round(
            TemperatureConverter.convert(value, UnitOfTemperature.CELSIUS, unit), 1
        )
    
    @property
    def native_current_temperature(self):
        """Return current temperature."""
        if self.coordinator.data:
            return self.coordinator.data.get("current_temp")
        return None

    @property
    def native_target_temperature(self):
        """Return the temperature we try to reach."""
        if self.coordinator.data:
            return self.coordinator.data.get("target_temp", self._target_temperature)
        return self._target_temperature

    # Home Assistant releases without the native_* water heater API only read the
    # names below. Newer releases use the native_* properties above and ignore
    # these, without logging a deprecation warning, as both are provided.
    @property
    def temperature_unit(self):
        """Return the unit of measurement (older Home Assistant releases)."""
        return self.native_temperature_unit

    @property
    def current_temperature(self):
        """Return current temperature (older Home Assistant releases)."""
        return self.native_current_temperature

    @property
    def target_temperature(self):
        """Return the target temperature (older Home Assistant releases)."""
        return self.native_target_temperature

    @property
    def current_operation(self):
        """Return current operation."""
        if self.coordinator.data:
            return self.coordinator.data.get("operation", "Off")
        return "Off"

    @property
    def operation_list(self):
        """Return the list of available operation modes."""
        return self._operation_list

    @property
    def min_temp(self):
        """Return the minimum temperature based on current mode."""
        current_mode = self.current_operation
        return self._mode_limits.get(current_mode, self._mode_limits["off"])["min"]

    @property
    def max_temp(self):
        """Return the maximum temperature based on current mode."""
        current_mode = self.current_operation
        return self._mode_limits.get(current_mode, self._mode_limits["off"])["max"]

    @property
    def icon(self):
        """Return the icon for the current operation mode."""
        mode_icons = {
            "Off": "mdi:power-off",
            "Eco": "mdi:leaf",
            "Performance": "mdi:speedometer",
            "Electric": "mdi:lightning-bolt"
        }
        current_op = self.current_operation
        return mode_icons.get(current_op, "mdi:water-boiler")

    @property
    def available(self) -> bool:
        """Return if entity is available."""
        return self.coordinator.last_update_success

    @property
    def extra_state_attributes(self):
        """Return additional state attributes."""
        attributes = {}
        
        # Add mode-specific temperature limits to attributes
        current_mode = self.current_operation
        attributes["temperature_limits"] = {
            "current_mode": current_mode,
            "min_temp": self._to_system_unit(self.min_temp),
            "max_temp": self._to_system_unit(self.max_temp),
            "all_modes": {
                mode: {key: self._to_system_unit(value) for key, value in limits.items()}
                for mode, limits in self._mode_limits.items()
            },
        }
        
        # Add additional sensor temperatures if enabled
        if self._enable_additional_sensors and self.coordinator.data:
            sensor_names = [
                "tank_top_temp",
                "tank_bottom_temp",
                "condensor_temp",
                "outdoor_temp",
                "exhaust_temp",
                "suction_temp",
            ]
            for sensor_name in sensor_names:
                if sensor_name in self.coordinator.data:
                    # Add temperature unit to the attribute name for clarity
                    attr_name = f"{sensor_name}_{self.hass.config.units.temperature_unit}"
                    attributes[attr_name] = self._to_system_unit(
                        self.coordinator.data[sensor_name]
                    )
                    
        return attributes

    async def async_added_to_hass(self):
        """Run when entity about to be added."""
        await super().async_added_to_hass()

        # Restore previous state
        old_state = await self.async_get_last_state()
        if old_state is not None:
            if old_state.attributes.get(ATTR_TEMPERATURE) is not None:
                # State attributes are stored in the system unit, not °C
                restored = TemperatureConverter.convert(
                    float(old_state.attributes.get(ATTR_TEMPERATURE)),
                    self.hass.config.units.temperature_unit,
                    UnitOfTemperature.CELSIUS,
                )
                # Skip implausible values, such as °C stored as °F by older versions
                lowest = min(limits["min"] for limits in self._mode_limits.values())
                highest = max(limits["max"] for limits in self._mode_limits.values())
                if lowest <= restored <= highest:
                    self._target_temperature = restored

    async def async_set_temperature(self, **kwargs):
        """Set new target temperature."""
        temperature = kwargs.get(ATTR_TEMPERATURE)
        if temperature is None:
            return
        
        # Validate temperature is within current mode's limits
        if temperature < self.min_temp or temperature > self.max_temp:
            _LOGGER.warning(
                "Temperature %s is outside allowed range (%s-%s) for %s mode",
                temperature, self.min_temp, self.max_temp, self.current_operation
            )
            # Clamp to valid range
            temperature = max(self.min_temp, min(temperature, self.max_temp))

        await self.coordinator.write_register("target_temp", temperature)

    async def async_set_operation_mode(self, operation_mode):
        """Set new operation mode."""
        # Check if target temperature needs adjustment for new mode
        if operation_mode in self._mode_limits:
            mode_limits = self._mode_limits[operation_mode]
            current_target = self.native_target_temperature
            
            if current_target and (current_target < mode_limits["min"] or current_target > mode_limits["max"]):
                # Adjust target to be within new mode's limits
                new_target = max(mode_limits["min"], min(current_target, mode_limits["max"]))
                _LOGGER.info(
                    "Adjusting target temperature from %s to %s for %s mode",
                    current_target, new_target, operation_mode
                )
                # Write the adjusted target temperature first
                await self.coordinator.write_register("target_temp", new_target)
        
        # Then change the operation mode
        await self.coordinator.write_register("operation_mode", operation_mode)

    @callback
    def _handle_coordinator_update(self) -> None:
        """Handle updated data from the coordinator."""
        self.async_write_ha_state()
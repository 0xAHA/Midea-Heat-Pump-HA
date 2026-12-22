"""Modbus coordinator for Midea Heat Pump Water Heater integration.""" 
import asyncio
import logging
import traceback
from datetime import timedelta
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from pymodbus.client import AsyncModbusTcpClient
from pymodbus.exceptions import ModbusException

from .const import (
    DOMAIN,
    CONF_MODBUS_UNIT,
    CONF_SCAN_INTERVAL,
    CONF_POWER_REGISTER,
    CONF_MODE_REGISTER,
    CONF_TEMP_REGISTER,
    CONF_TARGET_TEMP_REGISTER,
    CONF_STERILIZE_REGISTER,
    CONF_ECO_MODE_VALUE,
    CONF_PERFORMANCE_MODE_VALUE,
    CONF_ELECTRIC_MODE_VALUE,
    CONF_TEMP_OFFSET,
    CONF_TEMP_SCALE,
    CONF_TARGET_TEMP_OFFSET,
    CONF_TARGET_TEMP_SCALE,
    CONF_SENSORS_TEMP_OFFSET,
    CONF_SENSORS_TEMP_SCALE,
    CONF_ENABLE_ADDITIONAL_SENSORS,
    CONF_TANK_TOP_TEMP_REGISTER,
    CONF_TANK_BOTTOM_TEMP_REGISTER,
    CONF_CONDENSOR_TEMP_REGISTER,
    CONF_OUTDOOR_TEMP_REGISTER,
    CONF_EXHAUST_TEMP_REGISTER,
    CONF_SUCTION_TEMP_REGISTER,
    CONF_HEATER_ASSIST_REGISTER,
    CONF_SANITIZE_STATE_REGISTER,
    CONF_HEATER_ASSIST_TRIGGER_REGISTER,
    is_serial,
    connection_label,
)
from .serial_transport import async_acquire_serial_client, async_release_serial_client

_LOGGER = logging.getLogger(__name__)


class MideaModbusCoordinator(DataUpdateCoordinator):
    """Coordinate all modbus reads for Midea Heat Pump Water Heater."""

    def __init__(
        self,
        hass: HomeAssistant,
        config: dict,
    ) -> None:
        """Initialize the coordinator."""
        super().__init__(
            hass,
            _LOGGER,
            name="Midea Modbus",
            update_interval=timedelta(seconds=config.get(CONF_SCAN_INTERVAL, 60)),
        )
        self.config = config
        self.is_serial = is_serial(config)
        self.host = config.get("host")
        self.port = config.get("port")
        self.modbus_unit = config.get(CONF_MODBUS_UNIT, 1)

        # Store register addresses
        self.power_register = config.get(CONF_POWER_REGISTER)
        self.mode_register = config.get(CONF_MODE_REGISTER)
        self.temp_register = config.get(CONF_TEMP_REGISTER)
        self.target_temp_register = config.get(CONF_TARGET_TEMP_REGISTER)
        self.sterilize_register = config.get(CONF_STERILIZE_REGISTER)

        # Temperature scaling (general sensor / temp)
        # Keep backwards compatibility: use provided CONF_TEMP_* as fallback
        self.temp_offset = config.get(CONF_TEMP_OFFSET, 0.0)
        self.temp_scale = config.get(CONF_TEMP_SCALE, 1.0)

        # Target temp scaling (for writing/reading target temp)
        self.target_temp_offset = config.get(CONF_TARGET_TEMP_OFFSET, self.temp_offset)
        self.target_temp_scale = config.get(CONF_TARGET_TEMP_SCALE, self.temp_scale)

        # Additional sensors scaling (for tank_top, tank_bottom, condensor, outdoor, suction)
        self.sensors_temp_offset = config.get(CONF_SENSORS_TEMP_OFFSET, self.temp_offset)
        self.sensors_temp_scale = config.get(CONF_SENSORS_TEMP_SCALE, self.temp_scale)

        # Mode values for reverse lookup
        self.mode_values = {
            "eco": config.get(CONF_ECO_MODE_VALUE),
            "performance": config.get(CONF_PERFORMANCE_MODE_VALUE),
            "electric": config.get(CONF_ELECTRIC_MODE_VALUE),
        }
        self.value_to_mode = {v: k for k, v in self.mode_values.items() if v is not None}

        # Additional sensors configuration
        self.enable_additional_sensors = config.get(CONF_ENABLE_ADDITIONAL_SENSORS, True)
        self.additional_registers = {}
        if self.enable_additional_sensors:
            self.additional_registers = {
                "tank_top_temp": config.get(CONF_TANK_TOP_TEMP_REGISTER),
                "tank_bottom_temp": config.get(CONF_TANK_BOTTOM_TEMP_REGISTER),
                "condensor_temp": config.get(CONF_CONDENSOR_TEMP_REGISTER),
                "outdoor_temp": config.get(CONF_OUTDOOR_TEMP_REGISTER),
                "exhaust_temp": config.get(CONF_EXHAUST_TEMP_REGISTER),
                "suction_temp": config.get(CONF_SUCTION_TEMP_REGISTER),
            }

        # Diagnostic state registers (raw integer, no scaling)
        self.heater_assist_register = config.get(CONF_HEATER_ASSIST_REGISTER)
        self.sanitize_state_register = config.get(CONF_SANITIZE_STATE_REGISTER)
        self.heater_assist_trigger_register = config.get(CONF_HEATER_ASSIST_TRIGGER_REGISTER)

        # AsyncModbusTcpClient for TCP, or a SerialModbusClient (same call surface)
        # on a shared serial link for USB RS485 / ESPHome serial proxies
        self._client: Any = None
        self._lock = asyncio.Lock()
        self._pending_writes: dict[str, Any] = {}

    async def _async_update_data(self) -> dict[str, Any]:
        """Fetch all data from modbus."""
        try:
            # Process any pending writes first
            if self._pending_writes:
                _LOGGER.debug("Pending writes present before read: %s", self._pending_writes)
                await self._process_pending_writes()

            # Connect if needed
            if not self._client or not self._client.connected:
                await self._connect()

            data = {}

            # Read core registers
            async with self._lock:
                # Read power state
                try:
                    power_result = await self._client.read_holding_registers(
                        address=self.power_register,
                        count=1,
                        device_id=self.modbus_unit
                    )
                    if not power_result.isError():
                        data["power_state"] = bool(power_result.registers[0])
                        _LOGGER.debug("Read power register %s -> %s", self.power_register, power_result.registers[0])
                    else:
                        _LOGGER.warning("Failed to read power register %s : %s", self.power_register, power_result)
                except Exception as ex:
                    _LOGGER.exception("Exception reading power register: %s", ex)

                # Read mode
                try:
                    mode_result = await self._client.read_holding_registers(
                        address=self.mode_register,
                        count=1,
                        device_id=self.modbus_unit
                    )
                    if not mode_result.isError():
                        mode_value = mode_result.registers[0]
                        data["mode_value"] = mode_value
                        data["mode"] = self.value_to_mode.get(mode_value, "eco")
                        _LOGGER.debug("Read mode register %s -> raw=%s mapped=%s", self.mode_register, mode_value, data["mode"])
                    else:
                        _LOGGER.warning("Failed to read mode register %s : %s", self.mode_register, mode_result)
                except Exception as ex:
                    _LOGGER.exception("Exception reading mode register: %s", ex)

                # Read current temperature (sensors use temp_scale/temp_offset by default)
                try:
                    temp_result = await self._client.read_holding_registers(
                        address=self.temp_register,
                        count=1,
                        device_id=self.modbus_unit
                    )
                    if not temp_result.isError():
                        raw_temp = temp_result.registers[0]
                        data["current_temp"] = (raw_temp * self.temp_scale) + self.temp_offset
                        data["current_temp_raw"] = raw_temp
                        _LOGGER.debug(
                            "Read temp register %s -> raw=%s scaled=%s (scale=%s offset=%s)",
                            self.temp_register, raw_temp, data["current_temp"], self.temp_scale, self.temp_offset
                        )
                    else:
                        _LOGGER.warning("Failed to read temperature register %s : %s", self.temp_register, temp_result)
                except Exception as ex:
                    _LOGGER.exception("Exception reading temperature register: %s", ex)

                # Read target temperature (apply target scaling)
                try:
                    target_result = await self._client.read_holding_registers(
                        address=self.target_temp_register,
                        count=1,
                        device_id=self.modbus_unit
                    )
                    if not target_result.isError():
                        raw_target = target_result.registers[0]
                        data["target_temp_raw"] = raw_target
                        data["target_temp"] = (raw_target * self.target_temp_scale) + self.target_temp_offset
                        _LOGGER.debug(
                            "Read target temp register %s -> raw=%s scaled=%s (scale=%s offset=%s)",
                            self.target_temp_register, raw_target, data["target_temp"],
                            self.target_temp_scale, self.target_temp_offset
                        )
                    else:
                        _LOGGER.warning("Failed to read target temperature register %s : %s", self.target_temp_register, target_result)
                except Exception as ex:
                    _LOGGER.exception("Exception reading target temperature register: %s", ex)

                # Read sterilize mode
                if self.sterilize_register is not None:
                    try:
                        sterilize_result = await self._client.read_holding_registers(
                            address=self.sterilize_register,
                            count=1,
                            device_id=self.modbus_unit
                        )
                        if not sterilize_result.isError():
                            sterilize_value = sterilize_result.registers[0]
                            data["sterilize_mode"] = bool(sterilize_value)
                            _LOGGER.debug("Read sterilize register %s -> %s", self.sterilize_register, sterilize_value)
                        else:
                            _LOGGER.warning("Failed to read sterilize register %s : %s", self.sterilize_register, sterilize_result)
                    except Exception as ex:
                        _LOGGER.exception("Exception reading sterilize register: %s", ex)

                # Determine operation state
                if data.get("power_state", False):
                    data["operation"] = data.get("mode", "eco")
                else:
                    data["operation"] = "off"

                # Read additional sensors if enabled
                if self.enable_additional_sensors:
                    for sensor_name, register in self.additional_registers.items():
                        if register is None:
                            _LOGGER.debug("No register configured for sensor %s, skipping", sensor_name)
                            continue

                        try:
                            result = await self._client.read_holding_registers(
                                address=register,
                                count=1,
                                device_id=self.modbus_unit
                            )

                            if not result.isError():
                                raw_value = result.registers[0]

                                # Apply correct scaling:
                                # exhaust_temp — keep raw value (as original code implied), otherwise use sensors scaling
                                if sensor_name == "exhaust_temp":
                                    data[sensor_name] = raw_value
                                    _LOGGER.debug("Read %s register %s -> raw=%s (no scaling)", sensor_name, register, raw_value)
                                else:
                                    data[sensor_name] = (raw_value * self.sensors_temp_scale) + self.sensors_temp_offset
                                    _LOGGER.debug(
                                        "Read %s register %s -> raw=%s scaled=%s (scale=%s offset=%s)",
                                        sensor_name, register, raw_value, data[sensor_name],
                                        self.sensors_temp_scale, self.sensors_temp_offset
                                    )
                            else:
                                _LOGGER.debug("Failed to read %s register %s : %s", sensor_name, register, result)
                        except Exception as ex:
                            _LOGGER.exception("Error reading %s: %s", sensor_name, ex)

                # Read diagnostic state registers (raw integer, no scaling)
                for reg_name, register in [
                    ("heater_assist_raw", self.heater_assist_register),
                    ("sanitize_state_raw", self.sanitize_state_register),
                    ("heater_assist_trigger_raw", self.heater_assist_trigger_register),
                ]:
                    if register is None:
                        continue
                    try:
                        result = await self._client.read_holding_registers(
                            address=register,
                            count=1,
                            device_id=self.modbus_unit
                        )
                        if not result.isError():
                            data[reg_name] = result.registers[0]
                            _LOGGER.debug("Read %s register %s -> %s", reg_name, register, data[reg_name])
                        else:
                            _LOGGER.debug("Failed to read %s register %s: %s", reg_name, register, result)
                    except Exception as ex:
                        _LOGGER.exception("Error reading %s: %s", reg_name, ex)

            _LOGGER.debug("Modbus data updated: %s", data)
            return data

        except ModbusException as err:
            _LOGGER.exception("ModbusException during update: %s", err)
            raise UpdateFailed(f"Modbus communication error: {err}")
        except Exception as err:
            _LOGGER.error("Unexpected error: %s\n%s", err, traceback.format_exc())
            raise UpdateFailed(f"Unexpected error: {err}")

    async def _connect(self) -> None:
        """Establish modbus connection."""
        if self.is_serial:
            await self._connect_serial()
            return

        try:
            if self._client:
                try:
                    self._client.close()
                except Exception:
                    _LOGGER.debug("Error closing previous client (ignored)")

            self._client = AsyncModbusTcpClient(
                host=self.host,
                port=self.port,
                timeout=5
            )

            connected = await self._client.connect()
            if not connected:
                raise UpdateFailed("Failed to connect to modbus device")

            _LOGGER.info("Connected to modbus device at %s:%s (device_id=%s)", self.host, self.port, self.modbus_unit)

        except Exception as err:
            _LOGGER.exception("Connection failed: %s", err)
            raise UpdateFailed(f"Connection failed: {err}")

    async def _connect_serial(self) -> None:
        """Open (or reuse) the shared serial link for this port."""
        try:
            if self._client is None:
                self._client = await async_acquire_serial_client(self.hass, self.config)

            if not await self._client.connect():
                raise UpdateFailed("Failed to open serial port")

            _LOGGER.info(
                "Connected to modbus device on %s (device_id=%s)",
                connection_label(self.config), self.modbus_unit,
            )

        except UpdateFailed:
            raise
        except Exception as err:
            _LOGGER.error("Serial connection failed: %s", err)
            raise UpdateFailed(f"Serial connection failed: {err}")

    async def _process_pending_writes(self) -> None:
        """Process any pending write operations."""
        if not self._pending_writes:
            return
            
        async with self._lock:
            for operation, params in self._pending_writes.items():
                try:
                    if operation == "target_temp":
                        # Log the incoming request
                        _LOGGER.info("Target temp write requested: %s°C", params)
                        
                        # Check if target temp uses scaling
                        if self.target_temp_scale != 1.0 or self.target_temp_offset != 0.0:
                            # Reverse the scaling when writing back
                            raw_value = round((params - self.target_temp_offset) / self.target_temp_scale)
                            _LOGGER.info("Writing target temp with scaling: %s°C -> raw value %d (scale=%s, offset=%s)", 
                                        params, raw_value, self.target_temp_scale, self.target_temp_offset)
                        else:
                            # No scaling - write the value directly
                            raw_value = round(params)
                            _LOGGER.info("Writing target temp without scaling: %s°C -> raw value %d", params, raw_value)
                        
                        # Validate the value is within reasonable bounds
                        if raw_value < 0 or raw_value > 100:
                            _LOGGER.error("Raw value %d seems out of bounds (0-100), check configuration", raw_value)
                        
                        _LOGGER.info("Sending write_register: address=%d, value=%d, device_id=%d", 
                                    self.target_temp_register, raw_value, self.modbus_unit)
                        
                        result = await self._client.write_register(
                            address=self.target_temp_register,
                            value=raw_value,
                            device_id=self.modbus_unit
                        )
                        if result.isError():
                            _LOGGER.error("Failed to write target temperature %s (raw=%d): %s", 
                                        params, raw_value, result)
                        else:
                            _LOGGER.info("Successfully wrote target temp = %s (raw=%d)", params, raw_value)
                    
                    elif operation == "power_state":
                        result = await self._client.write_register(
                            address=self.power_register,
                            value=1 if params else 0,
                            device_id=self.modbus_unit
                        )
                        if result.isError():
                            _LOGGER.error("Failed to write power state: %s", result)
                        else:
                            _LOGGER.debug("Successfully wrote power state = %s", params)
                    
                    elif operation == "mode":
                        # Use lowercase mode values
                        if params in self.mode_values:
                            result = await self._client.write_register(
                                address=self.mode_register,
                                value=self.mode_values[params],
                                device_id=self.modbus_unit
                            )
                            if result.isError():
                                _LOGGER.error("Failed to write mode: %s", result)
                            else:
                                _LOGGER.debug("Successfully wrote mode = %s", params)

                    elif operation == "sterilize_mode":
                        if self.sterilize_register is not None:
                            result = await self._client.write_register(
                                address=self.sterilize_register,
                                value=1 if params else 0,
                                device_id=self.modbus_unit
                            )
                            if result.isError():
                                _LOGGER.error("Failed to write sterilize mode: %s", result)
                            else:
                                _LOGGER.debug("Successfully wrote sterilize mode = %s", params)

                    elif operation == "heater_assist_trigger":
                        if self.heater_assist_trigger_register is not None:
                            result = await self._client.write_register(
                                address=self.heater_assist_trigger_register,
                                value=params,
                                device_id=self.modbus_unit
                            )
                            if result.isError():
                                _LOGGER.error("Failed to write heater assist trigger: %s", result)
                            else:
                                _LOGGER.debug("Successfully wrote heater assist trigger = %s", params)

                    elif operation == "operation_mode":
                        # Handle water heater operation mode changes (now lowercase!)
                        if params == "off":  # lowercase!
                            # Turn off power
                            result = await self._client.write_register(
                                address=self.power_register,
                                value=0,
                                device_id=self.modbus_unit
                            )
                        elif params in self.mode_values:  # mode_values should have lowercase keys
                            # Set mode first, then turn on power
                            mode_result = await self._client.write_register(
                                address=self.mode_register,
                                value=self.mode_values[params],
                                device_id=self.modbus_unit
                            )
                            if not mode_result.isError():
                                power_result = await self._client.write_register(
                                    address=self.power_register,
                                    value=1,
                                    device_id=self.modbus_unit
                                )
                                if power_result.isError():
                                    _LOGGER.error("Failed to turn on power after mode change")
                            else:
                                _LOGGER.error("Failed to set mode %s", params)
                        
                        _LOGGER.debug("Successfully set operation mode = %s", params)
                            
                except Exception as err:
                    _LOGGER.error("Error writing %s: %s", operation, err)
            
            # Clear pending writes after processing
            self._pending_writes.clear()

    async def write_register(self, operation: str, value: Any) -> bool:
        """Queue a register write and immediately read back status."""
        self._pending_writes[operation] = value
        
        # Process the write immediately
        await self._process_pending_writes()
        
        # Immediately read back the relevant registers to update UI
        try:
            async with self._lock:
                if operation == "target_temp":
                    # Read back target temp after write
                    result = await self._client.read_holding_registers(
                        address=self.target_temp_register,
                        count=1,
                        device_id=self.modbus_unit
                    )
                    if not result.isError() and result.registers:
                        raw_target = result.registers[0]
                        self.data["target_temp"] = (raw_target * self.target_temp_scale) + self.target_temp_offset
                        _LOGGER.debug("Read back target temp: %s", self.data["target_temp"])
                        
                elif operation == "power_state":
                    # Read back power state after write
                    result = await self._client.read_holding_registers(
                        address=self.power_register,
                        count=1,
                        device_id=self.modbus_unit
                    )
                    if not result.isError() and result.registers:
                        self.data["power_state"] = bool(result.registers[0])
                        # Update operation based on power state
                        if not self.data["power_state"]:
                            self.data["operation"] = "off"
                        _LOGGER.debug("Read back power state: %s", self.data["power_state"])
                        
                elif operation == "mode":
                    # Read back mode after write
                    result = await self._client.read_holding_registers(
                        address=self.mode_register,
                        count=1,
                        device_id=self.modbus_unit
                    )
                    if not result.isError() and result.registers:
                        mode_value = result.registers[0]
                        self.data["mode_value"] = mode_value
                        self.data["mode"] = self.value_to_mode.get(mode_value, "eco")
                        if self.data.get("power_state", False):
                            self.data["operation"] = self.data["mode"]
                        _LOGGER.debug("Read back mode: %s", self.data["mode"])

                elif operation == "sterilize_mode":
                    # Read back sterilize mode after write
                    if self.sterilize_register is not None:
                        result = await self._client.read_holding_registers(
                            address=self.sterilize_register,
                            count=1,
                            device_id=self.modbus_unit
                        )
                        if not result.isError() and result.registers:
                            self.data["sterilize_mode"] = bool(result.registers[0])
                            _LOGGER.debug("Read back sterilize mode: %s", self.data["sterilize_mode"])

                elif operation == "heater_assist_trigger":
                    if self.heater_assist_trigger_register is not None:
                        result = await self._client.read_holding_registers(
                            address=self.heater_assist_trigger_register,
                            count=1,
                            device_id=self.modbus_unit
                        )
                        if not result.isError() and result.registers:
                            self.data["heater_assist_trigger_raw"] = result.registers[0]
                            _LOGGER.debug("Read back heater assist trigger: %s", self.data["heater_assist_trigger_raw"])

                elif operation == "operation_mode":
                    # After setting operation mode, read both power and mode
                    power_result = await self._client.read_holding_registers(
                        address=self.power_register,
                        count=1,
                        device_id=self.modbus_unit
                    )
                    mode_result = await self._client.read_holding_registers(
                        address=self.mode_register,
                        count=1,
                        device_id=self.modbus_unit
                    )
                    
                    if not power_result.isError() and power_result.registers:
                        self.data["power_state"] = bool(power_result.registers[0])
                        
                    if not mode_result.isError() and mode_result.registers:
                        mode_value = mode_result.registers[0]
                        self.data["mode_value"] = mode_value
                        self.data["mode"] = self.value_to_mode.get(mode_value, "eco")
                        
                    # Update operation based on combined state
                    if self.data.get("power_state", False):
                        self.data["operation"] = self.data.get("mode", "eco")
                    else:
                        self.data["operation"] = "off"
                        
                    _LOGGER.debug("Read back operation: %s", self.data["operation"])
            
            # Notify all listeners that data has been updated
            self.async_set_updated_data(self.data)
            
        except Exception as err:
            _LOGGER.error("Error reading back after write: %s", err)
        
        return True

    async def async_shutdown(self) -> None:
        """Shutdown the coordinator and close connections."""
        if self._client and self.is_serial:
            self._client = None
            await async_release_serial_client(self.hass, self.config)
        elif self._client:
            try:
                self._client.close()
            except Exception:
                _LOGGER.debug("Error closing client on shutdown (ignored)")
            self._client = None

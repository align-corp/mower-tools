#!/usr/bin/env python3

import serial
import struct
import time

# Serial port

# Protocol constants
USB_PROTO_HEADER = 0xA1
USB_PROTO_MAX_PAYLOAD = 128  # must match firmware lib/UsbProtocol/UsbProtocol.h

# Command codes
USB_CMD_GET_PARAM = 0x01
USB_CMD_SET_PARAM = 0x02
USB_CMD_GET_STATE = 0x03
USB_CMD_GET_VERSION = 0x04
USB_CMD_REBOOT = 0x05
USB_CMD_GET_STATE_DRV = 0x07
USB_CMD_RESPONSE_OK = 0x80
USB_CMD_RESPONSE_ERR = 0x81

# Error codes
USB_ERR_INVALID_CMD = 0x01
USB_ERR_INVALID_CRC = 0x02
USB_ERR_INVALID_PARAM = 0x03
USB_ERR_PARAM_ACCESS = 0x04
USB_ERR_INVALID_LENGTH = 0x05

# Parameter names for reference
# Version <= 0.2
PARAM_NAMES_V0 = {
    0: "Blade encoder min",
    1: "Blade encoder max",
    2: "Blade encoder now",
    3: "Blade hysteresis start",
    4: "Blade hysteresis stop",
    5: "Blade setting bitmask",
    6: "Time engine [min]",
    7: "Time mower [min]",
    8: "Engine Choke CH",
}

# Version >= 0.3, < 2.0
PARAM_NAMES_V1 = {
    0: "Time engine [min]",
    1: "Time mower [min]",
    2: "Engine choke CH",
    3: "Engine RPM multiplier",
    4: "Blade encoder min",
    5: "Blade encoder max",
    6: "Blade encoder now",
    7: "Blade hysteresis start",
    8: "Blade hysteresis stop",
    9: "Blade middle per mille",
    10: "Blade setting bitmask",
}

# Version >= 2.0
PARAM_NAMES_V2 = {
    **PARAM_NAMES_V1,
    11: "Blade height min [cm]",
    12: "Blade height max [cm]",
    13: "M1 fault",  # last driver fault code, latched; set 0 to clear
    14: "M2 fault",
}

PARAM_REVISIONS = [PARAM_NAMES_V0, PARAM_NAMES_V1, PARAM_NAMES_V2]  # index = FRAM revision

# Magic value written to the "M1 fault" param to set the driver parameters
DRV_SET_PARAMS_MAGIC = 1111


def revision_from_version(major, minor):
    """Determine FRAM revision from firmware version"""
    if major == 0 and minor <= 2:
        return 0
    if major < 2:
        return 1
    return 2


def has_motor_driver(major, minor):
    """True if the firmware supports the RS485 motor driver (version > 2.0)"""
    return (major, minor) >= (2, 0)


STATUS_NAMES = {
    0: "Voltage",
    1: "RPM",
    2: "Engine ON",
    3: "Blade desired position",
    4: "Blade actual position",
    5: "RC protocol",
    6: "RC failsafe",
}
STATUS_RC_CH_FIRST = 7
RC_CHANNELS = 16        # channels in the state response
RC_CHANNELS_SHOWN = 10  # channels displayed by the tools
for _ch in range(RC_CHANNELS_SHOWN):
    STATUS_NAMES[STATUS_RC_CH_FIRST + _ch] = f"RC CH{_ch + 1}"

# RC protocol IDs reported in the state response
RC_PROTOCOL_NAMES = {
    0: "detecting",
    1: "ABUS",
    2: "CRSF",
}

# RS485 motor driver (ESC) state, keys of get_state_drv()
DRV_STATUS_NAMES = {
    0: "ESC online",
    1: "M1 fault",
    2: "M2 fault",
    3: "Reserved", # M1 RPM
    4: "Reserved", # M2 RPM
    5: "M1 current",
    6: "M2 current",
    7: "M1 command",
    8: "M2 command",
    9: "ESC temperature [C]",
    10: "Reserved", # Voltage
    11: "ESC mode",
}

# Per motor fault codes reported by the driver
DRV_FAULT_NAMES = {
    0: "OK",
    1: "overcurrent",
    2: "phase loss/stall",
    3: "over temperature",
}

# Mixing mode reported by the driver
DRV_MODE_NAMES = {
    0: "no mixing",
    1: "mixing",
}

# PARAM_BLADE_BITMASK bit definitions
BLADE_BITMASK_ENCODER_SELECT = 0x01  # bit 0: 0=Encoder A, 1=Encoder B

ERROR_NAMES = {
    USB_ERR_INVALID_CMD: "Invalid command",
    USB_ERR_INVALID_CRC: "Invalid checksum",
    USB_ERR_INVALID_PARAM: "Invalid parameter ID",
    USB_ERR_PARAM_ACCESS: "Parameter access failed",
    USB_ERR_INVALID_LENGTH: "Invalid payload length"
}


class UsbProtocolClient:
    def __init__(self, port, baudrate=115200, timeout=1.0):
        """
        Initialize USB protocol client

        Args:
            port: Serial port device
            baudrate: Baud rate (default 115200)
            timeout: Read timeout in seconds
        """
        self.ser = serial.Serial(port, baudrate, timeout=timeout)
        time.sleep(0.1)  # Wait for connection to stabilize
        self.param_revision = len(PARAM_REVISIONS)-1

    @property
    def param_names(self):
        return PARAM_REVISIONS[self.param_revision]

    def _calculate_checksum(self, cmd, payload):
        """Calculate protocol checksum (ABUS-style)"""
        crc = USB_PROTO_HEADER + cmd + len(payload)
        for b in payload:
            crc += b
        crc ^= 0xFFFF
        return crc & 0xFFFF

    def _send_packet(self, cmd, payload):
        """Send a protocol packet"""
        if len(payload) > USB_PROTO_MAX_PAYLOAD:
            raise ValueError(f"Payload too long: {len(payload)} > {USB_PROTO_MAX_PAYLOAD}")
        packet = bytearray([USB_PROTO_HEADER, cmd, len(payload)])
        packet.extend(payload)
        crc = self._calculate_checksum(cmd, payload)
        packet.extend(struct.pack('<H', crc))  # Little-endian 16-bit
        self.ser.write(packet)

    def _receive_packet(self, timeout=1.0):
        """Receive and parse a protocol packet"""
        start = time.time()

        # Wait for header
        while time.time() - start < timeout:
            b = self.ser.read(1)
            if len(b) == 1 and b[0] == USB_PROTO_HEADER:
                break
        else:
            raise TimeoutError("No response header received")

        # Read cmd and length
        data = self.ser.read(2)
        if len(data) != 2:
            raise RuntimeError("Incomplete packet (cmd/len)")

        cmd, length = data[0], data[1]
        if length > USB_PROTO_MAX_PAYLOAD:
            raise RuntimeError(f"Invalid payload length: {length} > {USB_PROTO_MAX_PAYLOAD}")

        # Read payload + checksum (2 bytes)
        data = self.ser.read(length + 2)
        if len(data) != length + 2:
            raise RuntimeError("Incomplete packet (payload/checksum)")

        payload = data[:length]
        crc_received = struct.unpack('<H', data[length:length+2])[0]

        # Validate checksum
        crc_calculated = self._calculate_checksum(cmd, payload)
        if crc_received != crc_calculated:
            raise RuntimeError(f"Checksum mismatch: expected {crc_calculated:04X}, got {crc_received:04X}")

        return cmd, payload

    def get_param(self, param_id):
        """
        Get parameter value

        Args:
            param_id: Parameter ID

        Returns:
            Parameter value (int32_t)
        """
        if param_id < 0 or param_id >= len(self.param_names):
            raise ValueError(f"Invalid parameter ID: {param_id}")

        # Send request
        self._send_packet(USB_CMD_GET_PARAM, [param_id])

        # Receive response
        cmd, payload = self._receive_packet()

        # Check for error
        if cmd == USB_CMD_RESPONSE_ERR:
            error_code = payload[0] if len(payload) > 0 else 0
            error_msg = ERROR_NAMES.get(error_code, f"Unknown error {error_code}")
            raise RuntimeError(f"Error: {error_msg}")

        # Validate response
        if cmd != USB_CMD_RESPONSE_OK or len(payload) != 5:
            raise RuntimeError(f"Invalid response: cmd={cmd:02X}, len={len(payload)}")

        # Parse response: [PARAM_ID] [VALUE_0] [VALUE_1] [VALUE_2] [VALUE_3]
        received_id = payload[0]
        if received_id != param_id:
            raise RuntimeError(f"Parameter ID mismatch: expected {param_id}, got {received_id}")

        value = struct.unpack('<i', payload[1:5])[0]  # int32_t little-endian
        return value

    def set_param(self, param_id, value):
        """
        Set parameter value

        Args:
            param_id: Parameter ID
            value: Parameter value (int32_t)

        Returns:
            True on success
        """
        if param_id < 0 or param_id >= len(self.param_names):
            raise ValueError(f"Invalid parameter ID: {param_id}")

        # Build payload: [PARAM_ID] [VALUE_0] [VALUE_1] [VALUE_2] [VALUE_3]
        payload = bytearray([param_id])
        payload.extend(struct.pack('<i', value))  # int32_t little-endian

        # Send request
        self._send_packet(USB_CMD_SET_PARAM, payload)

        # Receive response
        cmd, payload = self._receive_packet()

        # Check for error
        if cmd == USB_CMD_RESPONSE_ERR:
            error_code = payload[0] if len(payload) > 0 else 0
            error_msg = ERROR_NAMES.get(error_code, f"Unknown error {error_code}")
            raise RuntimeError(f"Error: {error_msg}")

        # Validate response
        if cmd != USB_CMD_RESPONSE_OK or len(payload) != 1:
            raise RuntimeError(f"Invalid response: cmd={cmd:02X}, len={len(payload)}")

        return True

    def get_version(self):
        """
        Get firmware version

        Returns:
            Tuple of (major, minor) version numbers
        """
        # Send request
        self._send_packet(USB_CMD_GET_VERSION, [])

        # Receive response
        cmd, payload = self._receive_packet()

        # Check for error
        if cmd == USB_CMD_RESPONSE_ERR:
            error_code = payload[0] if len(payload) > 0 else 0
            error_msg = ERROR_NAMES.get(error_code, f"Unknown error {error_code}")
            raise RuntimeError(f"Error: {error_msg}")

        # Validate response
        if cmd != USB_CMD_RESPONSE_OK or len(payload) != 2:
            raise RuntimeError(f"Invalid response: cmd={cmd:02X}, len={len(payload)}")

        major, minor = payload[0], payload[1]
        self.param_revision = revision_from_version(major, minor)
        return (major, minor)

    def get_state(self):
        """
        Get device state (voltage, RPM, engine status, RC input)

        Returns:
            Dictionary keyed like STATUS_NAMES. RC entries (protocol,
            failsafe, channels) are only present when the firmware
            reports them (43 byte state response).
        """
        # Send request
        self._send_packet(USB_CMD_GET_STATE, [])

        # Receive response
        cmd, payload = self._receive_packet()

        # Check for error
        if cmd == USB_CMD_RESPONSE_ERR:
            error_code = payload[0] if len(payload) > 0 else 0
            error_msg = ERROR_NAMES.get(error_code, f"Unknown error {error_code}")
            raise RuntimeError(f"Error: {error_msg}")

        # Validate response: 9 bytes on older firmware, 43 bytes with RC status
        if cmd != USB_CMD_RESPONSE_OK or len(payload) not in (9, 11 + RC_CHANNELS * 2):
            raise RuntimeError(f"Invalid response: cmd={cmd:02X}, len={len(payload)}")

        # Parse response: [VOLT_L] [VOLT_H] [RPM_L] [RPM_H] [ENGINE_ON]
        shorts = struct.unpack('<HHBhh', payload[:9]) # H=unsigned short, h=signed short, B=unsigned byte
        voltage_mv = shorts[0]
        rpm = shorts[1]
        engine_on = shorts[2]
        blade_des_pos = shorts[3]
        blade_pos = shorts[4]

        state = {
            0: voltage_mv / 1000.0,  # Convert to volts
            1: rpm,
            2: engine_on,
            3: blade_des_pos,
            4: blade_pos
        }

        # Parse RC status: [RC_PROTO] [RC_FAILSAFE] [CH1_L] [CH1_H] ... [CH16_L] [CH16_H]
        if len(payload) > 9:
            protocol = payload[9]
            failsafe = payload[10]
            channels = struct.unpack(f'<{RC_CHANNELS}H', payload[11:11 + RC_CHANNELS * 2])
            state[5] = RC_PROTOCOL_NAMES.get(protocol, f"unknown ({protocol})")
            state[6] = "YES" if failsafe else "NO"
            for ch, pwm in enumerate(channels[:RC_CHANNELS_SHOWN]):
                state[STATUS_RC_CH_FIRST + ch] = pwm

        return state

    def get_state_drv(self):
        """
        Get RS485 motor driver (ESC) state

        Returns:
            Dictionary keyed like DRV_STATUS_NAMES. Telemetry values are from
            the last frame received: only meaningful while "ESC online" is YES.

        Raises:
            RuntimeError "Invalid command" on firmware without a motor driver
        """
        # Send request
        self._send_packet(USB_CMD_GET_STATE_DRV, [])

        # Receive response
        cmd, payload = self._receive_packet()

        # Check for error
        if cmd == USB_CMD_RESPONSE_ERR:
            error_code = payload[0] if len(payload) > 0 else 0
            error_msg = ERROR_NAMES.get(error_code, f"Unknown error {error_code}")
            raise RuntimeError(f"Error: {error_msg}")

        # Validate response
        if cmd != USB_CMD_RESPONSE_OK or len(payload) != 18:
            raise RuntimeError(f"Invalid response: cmd={cmd:02X}, len={len(payload)}")

        # Parse response: [ONLINE] [FAULT1] [FAULT2] [VOLTAGE] [TEMP]
        #                 [RPM1] [RPM2] [CUR1] [CUR2] [MODE] [CMD1] [CMD2]
        (online, fault1, fault2, voltage, temp,
         rpm1, rpm2, cur1, cur2, mode, cmd1, cmd2) = struct.unpack('<BBBBBhhhhBhh', payload)

        def fault_name(f):
            return DRV_FAULT_NAMES.get(f, f"unknown ({f})")

        return {
            0: "YES" if online else "NO",
            1: fault_name(fault1),
            2: fault_name(fault2),
            3: rpm1,
            4: rpm2,
            5: cur1,
            6: cur2,
            7: cmd1,
            8: cmd2,
            9: temp,
            10: voltage,
            11: DRV_MODE_NAMES.get(mode, f"unknown ({mode})"),
        }

    def reboot(self):
        """
        Reboot device

        Note: Device will disconnect after this command
        """
        # Send request
        self._send_packet(USB_CMD_REBOOT, [])

        # Try to receive response (device will reboot quickly)
        try:
            cmd, payload = self._receive_packet(timeout=0.5)

            # Check for error
            if cmd == USB_CMD_RESPONSE_ERR:
                error_code = payload[0] if len(payload) > 0 else 0
                error_msg = ERROR_NAMES.get(error_code, f"Unknown error {error_code}")
                raise RuntimeError(f"Error: {error_msg}")

            # Validate response
            if cmd != USB_CMD_RESPONSE_OK:
                raise RuntimeError(f"Invalid response: cmd={cmd:02X}")

        except (TimeoutError, serial.SerialException):
            # Expected - device is rebooting
            pass

        return True

    def close(self):
        """Close serial connection"""
        if self.ser and self.ser.is_open:
            self.ser.close()


"""
TI INA228 power monitor, on the Matek I2C-INA-BM: bus voltage, current, power,
die temperature, and the energy and charge the chip adds up by itself.

The chip is configured only when it isn't already: on its first read after it
got power, and again after a power cut resets it. Configuring clears energy
and charge, so they count from then on, across app restarts. A read that
configures it waits for its first values, which would otherwise read 0.
"""
import logging
import time

from pi_tracker.sensors.base import BaseSensorManager

log = logging.getLogger(__name__)

# Registers (TI datasheet, table 7-3), MSB first on the bus
CONFIG = 0x00
ADC_CONFIG = 0x01
SHUNT_CAL = 0x02
VBUS = 0x05
DIETEMP = 0x06
CURRENT = 0x07
POWER = 0x08
ENERGY = 0x09
CHARGE = 0x0A
DEVICE_ID = 0x3F

DIE_ID = 0x228                # DEVICE_ID bits 15-4; an INA238 gives 0x238

# The Matek I2C-INA-BM
SHUNT_OHM = 0.0002            # 0.2 mΩ
MAX_CURRENT_A = 204.8         # its burst rating, and the ±40.96 mV range on that shunt

CONFIG_RSTACC = 0x4000        # clears ENERGY and CHARGE
CONFIG_ADCRANGE = 0x0010      # shunt range ±40.96 mV instead of ±163.84 mV: 4 times finer
# Continuous bus, shunt and temperature (MODE Fh), 1052 µs each, averaged over 256:
# a new value about every 0.8 s. Written last when configuring, so it marks a configured chip.
ADC_CONFIG_VALUE = 0xF << 12 | 5 << 9 | 5 << 6 | 5 << 3 | 5
FIRST_VALUES_S = 1.0          # after configuring, until the first of those values is in

VBUS_LSB_V = 195.3125e-6
DIETEMP_LSB_C = 7.8125e-3
SECONDS_PER_HOUR = 3600


class INA228(BaseSensorManager):
    def __init__(self, bus, address, shunt_ohm=SHUNT_OHM, max_current_a=MAX_CURRENT_A, sleep=time.sleep):
        super().__init__(bus, address)
        self._sleep = sleep
        self._current_lsb = max_current_a / 2**19
        self._shunt_cal = round(13107.2e6 * self._current_lsb * shunt_ohm * 4)  # x4 for ADCRANGE 1
        if not 0 < self._shunt_cal <= 0x7FFF:
            raise ValueError("SHUNT_CAL %d doesn't fit in 15 bits" % self._shunt_cal)
        self._reads = 0

    def initialize(self):
        """Configure the chip unless it already is. True if it had to."""
        if self._read(ADC_CONFIG, 2) == ADC_CONFIG_VALUE:
            return False
        device_id = self._read(DEVICE_ID, 2)
        if device_id >> 4 != DIE_ID:
            raise RuntimeError("Not an INA228 at %#x: DEVICE_ID is %#06x (INA228 0x228x, INA238 0x238x)"
                               % (self._address, device_id))
        # Until now it counted at its default scale, so start the counts again. RSTACC is
        # cleared in a second write, in case it doesn't clear itself.
        self._write(CONFIG, CONFIG_RSTACC | CONFIG_ADCRANGE)
        self._write(CONFIG, CONFIG_ADCRANGE)
        self._write(SHUNT_CAL, self._shunt_cal)
        self._write(ADC_CONFIG, ADC_CONFIG_VALUE)
        return True

    def read_data(self):
        if self.initialize():
            if self._reads:
                log.warning("INA228 at %#x had lost its configuration (power cut?), configured again; "
                            "energy and charge start from 0", self._address)
            else:
                log.info("INA228 at %#x configured; energy and charge start from 0", self._address)
            # Its first averaged values take 0.8 s. Until they're in it reads 0 V, as if the bike battery were off
            self._sleep(FIRST_VALUES_S)
        self._reads += 1
        lsb = self._current_lsb
        return {
            'voltage_v': _signed(self._read(VBUS, 3) >> 4, 20) * VBUS_LSB_V,
            'current_a': _signed(self._read(CURRENT, 3) >> 4, 20) * lsb,
            'power_w': self._read(POWER, 3) * 3.2 * lsb,
            'energy_wh': self._read(ENERGY, 5) * 16 * 3.2 * lsb / SECONDS_PER_HOUR,
            'charge_ah': _signed(self._read(CHARGE, 5), 40) * lsb / SECONDS_PER_HOUR,
            'temperature_c': _signed(self._read(DIETEMP, 2), 16) * DIETEMP_LSB_C,
        }

    def _read(self, register, length):
        return int.from_bytes(bytes(self._bus.read_i2c_block_data(self._address, register, length)), 'big')

    def _write(self, register, value):
        self._bus.write_i2c_block_data(self._address, register, [value >> 8, value & 0xFF])


def _signed(value, bits):
    return value - (1 << bits) if value & (1 << (bits - 1)) else value

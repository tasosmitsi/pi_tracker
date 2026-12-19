import unittest

from pi_tracker.sensors import ina228
from pi_tracker.sensors.ina228 import INA228

SIZES = {ina228.CONFIG: 2, ina228.ADC_CONFIG: 2, ina228.SHUNT_CAL: 2, ina228.VBUS: 3, ina228.DIETEMP: 2,
         ina228.CURRENT: 3, ina228.POWER: 3, ina228.ENERGY: 5, ina228.CHARGE: 5, ina228.DEVICE_ID: 2}


def twos(value, bits):
    return value & ((1 << bits) - 1)


class FakeINA228:
    """Its registers as numbers, sent MSB first like the chip, at their reset values. Writes are recorded."""

    def __init__(self, device_id=0x2281, error=None):
        self.registers = dict.fromkeys(SIZES, 0)
        self.registers.update({ina228.ADC_CONFIG: 0xFB68, ina228.SHUNT_CAL: 0x1000, ina228.DEVICE_ID: device_id})
        self.writes = []
        self.error = error

    def read_i2c_block_data(self, address, register, length):
        if self.error:
            raise self.error
        assert length == SIZES[register], (register, length)
        return list(self.registers[register].to_bytes(length, 'big'))

    def write_i2c_block_data(self, address, register, data):
        value = int.from_bytes(bytes(data), 'big')
        self.writes.append((register, value))
        self.registers[register] = value & ~ina228.CONFIG_RSTACC if register == ina228.CONFIG else value


class ConfigureTest(unittest.TestCase):
    def setUp(self):
        self.sleeps = []

    def test_it_is_configured_on_the_first_read(self):
        chip = FakeINA228()
        with self.assertLogs('pi_tracker.sensors.ina228', 'INFO') as logs:
            INA228(chip, 0x45, sleep=self.sleeps.append).read_data()
        self.assertEqual(chip.writes, [
            (ina228.CONFIG, 0x4010),       # RSTACC and ADCRANGE: counts from 0, shunt range ±40.96 mV
            (ina228.CONFIG, 0x0010),
            (ina228.SHUNT_CAL, 4096),      # 13107.2e6 * 0.390625 mA * 0.2 mOhm * 4
            (ina228.ADC_CONFIG, 0xFB6D),   # continuous, 1052 us, 256 averages
        ])
        self.assertIn('configured; energy and charge start from 0', logs.output[0])
        self.assertEqual(self.sleeps, [ina228.FIRST_VALUES_S])  # its values read 0 until then

    def test_a_configured_chip_is_left_alone_so_its_counts_carry_on(self):
        # The app restarted, the board kept its power
        chip = FakeINA228()
        INA228(chip, 0x45, sleep=self.sleeps.append).read_data()
        chip.writes.clear()
        sensor = INA228(chip, 0x45, sleep=self.sleeps.append)
        sensor.read_data()
        sensor.read_data()
        self.assertEqual(chip.writes, [])
        self.assertEqual(self.sleeps, [ina228.FIRST_VALUES_S])  # only for the first read, which configured it

    def test_it_is_configured_again_after_a_power_cut(self):
        chip = FakeINA228()
        sensor = INA228(chip, 0x45, sleep=self.sleeps.append)
        sensor.read_data()
        chip.registers[ina228.ADC_CONFIG] = 0xFB68  # back to its reset value
        chip.writes.clear()
        with self.assertLogs('pi_tracker.sensors.ina228', 'WARNING') as logs:
            sensor.read_data()
        self.assertEqual(chip.writes[-1], (ina228.ADC_CONFIG, 0xFB6D))
        self.assertIn('lost its configuration', logs.output[0])
        self.assertEqual(self.sleeps, [ina228.FIRST_VALUES_S] * 2)

    def test_an_ina238_is_refused_and_left_alone(self):
        chip = FakeINA228(device_id=0x2381)
        with self.assertRaisesRegex(RuntimeError, 'Not an INA228 at 0x45: DEVICE_ID is 0x2381'):
            INA228(chip, 0x45, sleep=self.sleeps.append).read_data()
        self.assertEqual(chip.writes, [])

    def test_an_i2c_error_is_raised_for_the_timer_to_log(self):
        with self.assertRaises(OSError):
            INA228(FakeINA228(error=OSError(121, 'Remote I/O error')), 0x45, sleep=self.sleeps.append).read_data()


class ReadDataTest(unittest.TestCase):
    def reading(self, registers):
        chip = FakeINA228()
        sensor = INA228(chip, 0x45)
        sensor.initialize()
        chip.registers.update(registers)
        return sensor.read_data()

    def test_a_reading_while_riding(self):
        reading = self.reading({
            # 20-bit values sit in bits 23-4
            ina228.VBUS: 266240 << 4,          # x 195.3125 uV = 52 V
            ina228.CURRENT: 32000 << 4,        # x 0.390625 mA = 12.5 A
            ina228.POWER: 520000,              # x 3.2 x 0.390625 mA = 650 W
            ina228.ENERGY: 18_000_000,         # x 16 x 3.2 x 0.390625 mA = 360 kJ = 100 Wh
            ina228.CHARGE: 18_432_000,         # x 0.390625 mA = 7200 C = 2 Ah
            ina228.DIETEMP: 3200,              # x 7.8125 m°C = 25 °C
        })
        expected = {'voltage_v': 52.0, 'current_a': 12.5, 'power_w': 650.0,
                    'energy_wh': 100.0, 'charge_ah': 2.0, 'temperature_c': 25.0}
        self.assertEqual(reading.keys(), expected.keys())
        for name, value in expected.items():
            self.assertAlmostEqual(reading[name], value, places=9, msg=name)

    def test_current_and_charge_back_into_the_battery_are_negative(self):
        reading = self.reading({
            ina228.CURRENT: twos(-7680, 20) << 4,     # -3 A
            ina228.CHARGE: twos(-921_600, 40),        # -360 C = -0.1 Ah
            ina228.DIETEMP: twos(-704, 16),           # -5.5 °C
        })
        self.assertAlmostEqual(reading['current_a'], -3.0, places=9)
        self.assertAlmostEqual(reading['charge_ah'], -0.1, places=9)
        self.assertAlmostEqual(reading['temperature_c'], -5.5, places=9)

    def test_the_lsb_follows_the_shunt_and_the_maximum_current(self):
        chip = FakeINA228()
        INA228(chip, 0x45, shunt_ohm=0.0005, max_current_a=81.92).initialize()
        self.assertIn((ina228.SHUNT_CAL, 4096), chip.writes)  # 13107.2e6 * 81.92 / 2**19 * 0.5 mOhm * 4

    def test_a_shunt_cal_that_does_not_fit_is_refused(self):
        with self.assertRaises(ValueError):
            INA228(FakeINA228(), 0x45, shunt_ohm=0.01, max_current_a=204.8)


if __name__ == '__main__':
    unittest.main()

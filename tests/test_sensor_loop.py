import json
import unittest
from unittest import mock

from pi_tracker import history
from pi_tracker.sensor_loop import SensorLoop
from pi_tracker.sensors import thermistor

PRESSURE = {'pressure_hPa': 1017.37, 'temperature_C': 28.74}
LIGHT = {'R': 253, 'G': 251, 'B': 196, 'C': 0xbbce, 'RGB565': 0xffd8, 'RGB888': 0xfdfbc4,
         'LUX': 415, 'CT': 4441, 'INT': 0}
ADC = {'AIN0': 120.125, 'AIN1': 120.375, 'AIN2': 120.125, 'AIN3': 1574.625}  # from your log of 2026-11-14
I2C_ERROR = OSError(121, 'Remote I/O error')


class FakeSensor:
    """Gives the readings in turn, then keeps giving the last one. A reading that is an exception is raised.

    The first calls to initialize() raise `start_errors`, one each.
    """

    def __init__(self, *readings, start_errors=()):
        self.readings = list(readings)
        self.start_errors = list(start_errors)
        self.reads = self.starts = 0
        self.shut_down = False

    def initialize(self):
        self.starts += 1
        if self.start_errors:
            raise self.start_errors.pop(0)

    def shutdown(self):
        self.shut_down = True

    def read_data(self):
        self.reads += 1
        reading = self.readings.pop(0) if len(self.readings) > 1 else self.readings[0]
        if isinstance(reading, Exception):
            raise reading
        return reading


class Rounds:
    """Stands in for the stop event: lets run() go round `n` times without waiting."""

    def __init__(self, n):
        self.left = n

    def is_set(self):
        self.left -= 1
        return self.left < 0

    def wait(self, timeout):
        pass


class SensorLoopTest(unittest.TestCase):
    def setUp(self):
        self.pressure, self.light, self.adc = FakeSensor(PRESSURE), FakeSensor(LIGHT), FakeSensor(ADC)
        self.published = []

    def sensor_loop(self):
        return SensorLoop(self.pressure, self.light, self.adc,
                          publish=lambda topic, payload: self.published.append((topic, json.loads(payload))),
                          publish_every_s=5)

    def test_a_failing_sensor_does_not_stop_the_others(self):
        self.pressure = FakeSensor(I2C_ERROR)
        with self.assertLogs('pi_tracker.sensor_loop', 'ERROR') as logs:
            self.sensor_loop().read_all()
        self.assertEqual((self.light.reads, self.adc.reads), (1, 1))
        self.assertIn('LPS22HB failed', logs.output[0])
        self.assertIn('Remote I/O error', logs.output[0])

    def test_the_loop_goes_on_after_a_failure_and_logs_the_recovery(self):
        self.light = FakeSensor(ZeroDivisionError('float division by zero'), LIGHT)
        with self.assertLogs('pi_tracker.sensor_loop', 'INFO') as logs:
            self.sensor_loop().run(Rounds(3), 0.5)
        self.assertEqual((self.pressure.reads, self.light.reads, self.adc.reads), (3, 3, 3))
        self.assertIn('TCS34725 works again after 1 failures', logs.output[-1])

    def test_a_sensor_that_fails_to_start_is_started_again_next_round(self):
        # Your first cold run on 2026-11-18: the LPS22HB's first I2C read failed
        self.pressure = FakeSensor(PRESSURE, start_errors=[OSError(5, 'Input/output error')])
        with self.assertLogs('pi_tracker.sensor_loop', 'INFO') as logs:
            self.sensor_loop().run(Rounds(2), 0.5)
        self.assertEqual((self.pressure.starts, self.pressure.reads), (2, 1))
        self.assertEqual((self.light.reads, self.adc.reads), (2, 2))
        self.assertIn('LPS22HB failed', logs.output[0])
        self.assertIn('Input/output error', logs.output[0])
        self.assertIn('LPS22HB works again after 1 failures', logs.output[-1])

    def test_on_round_is_called_after_every_round(self):
        rounds = []
        sensor_loop = SensorLoop(self.pressure, self.light, self.adc, publish=lambda topic, payload: None,
                                 publish_every_s=5, on_round=lambda: rounds.append(self.adc.reads))
        sensor_loop.run(Rounds(3), 0.5)
        self.assertEqual(rounds, [1, 2, 3])  # each time after the round's reads

    def test_while_the_thermistors_are_paused_the_adc_is_left_alone(self):
        # The bike battery is off: the heater can't use them, and the other sensors carry on
        paused = [True]
        rounds = []
        sensor_loop = SensorLoop(self.pressure, self.light, self.adc,
                                 publish=lambda topic, payload: self.published.append(topic),
                                 publish_every_s=5, on_round=lambda: rounds.append(1),
                                 thermistors_paused=lambda: paused[0])
        sensor_loop.run(Rounds(3), 0.5)
        self.assertEqual((self.pressure.reads, self.light.reads, self.adc.starts, self.adc.reads), (3, 3, 0, 0))
        self.assertEqual(len(rounds), 3)  # the watchdog is still fed
        self.assertEqual(self.published, [])
        paused[0] = False
        sensor_loop.read_all()
        self.assertEqual((self.adc.starts, self.adc.reads), (1, 1))
        self.assertIn('telemetry/thermistor/AIN3', self.published)

    def test_each_sensor_is_started_once(self):
        self.sensor_loop().run(Rounds(3), 0.5)
        self.assertEqual((self.pressure.starts, self.light.starts, self.adc.starts), (1, 1, 1))

    def test_the_started_sensors_are_shut_down_when_the_loop_ends(self):
        self.light = FakeSensor(LIGHT, start_errors=[I2C_ERROR] * 5)  # doesn't start in 2 rounds
        with self.assertLogs('pi_tracker.sensor_loop', 'ERROR'):
            self.sensor_loop().run(Rounds(2), 0.5)
        self.assertEqual((self.pressure.shut_down, self.light.shut_down, self.adc.shut_down), (True, False, True))

    def test_a_repeated_error_is_logged_once_then_after_10_failures(self):
        self.light = FakeSensor(I2C_ERROR)
        with self.assertLogs('pi_tracker.sensor_loop', 'ERROR') as logs:
            self.sensor_loop().run(Rounds(10), 0.5)
        self.assertEqual(len(logs.output), 2)
        self.assertIn('Traceback', logs.output[0])
        self.assertIn('10 times in a row', logs.output[1])

    def test_every_channel_is_published_once_per_interval(self):
        sensor_loop = self.sensor_loop()
        sensor_loop.read_all()
        sensor_loop.read_all()
        expected = []
        for channel in ('AIN0', 'AIN1', 'AIN2', 'AIN3'):
            volts = ADC[channel] / 1000
            ohms = thermistor.resistance(volts)
            expected.append((f'telemetry/thermistor/{channel}', {
                'temperature_c': round(thermistor.temperature_c(ohms), 2),
                'voltage_v': round(volts, 4),
                'resistance_ohm': round(ohms)}))
        self.assertEqual(self.published, expected)

    def test_every_channel_is_logged(self):
        with self.assertLogs('pi_tracker.sensor_loop', 'DEBUG') as logs:
            self.sensor_loop().read_all()
        thermistor_lines = [line for line in logs.output if 'Thermistor' in line]
        self.assertEqual(len(thermistor_lines), 4)
        self.assertIn('Thermistor 26.89 °C (AIN3 1574.6 mV, 9201 ohm)', thermistor_lines[3])

    def test_an_open_thermistor_is_not_published_and_the_others_are(self):
        self.adc = FakeSensor(dict(ADC, AIN3=3280.0))  # just under the 3V3 rail
        with self.assertLogs('pi_tracker.sensor_loop', 'DEBUG') as logs:
            self.sensor_loop().read_all()
        self.assertEqual([topic for topic, _ in self.published],
                         ['telemetry/thermistor/AIN0', 'telemetry/thermistor/AIN1', 'telemetry/thermistor/AIN2'])
        self.assertIn('Thermistor: AIN3 at 3280.0 mV, open or shorted?', logs.output[-1])

    def test_each_thermistor_message_goes_to_the_history_too(self):
        self.adc = FakeSensor(dict(ADC, AIN3=3280.0))  # AIN3 open: it doesn't go out, so the history gets nothing
        recorded = []
        with mock.patch.object(history, 'record', recorded.append), \
                self.assertLogs('pi_tracker.sensor_loop', 'DEBUG'):
            sensor_loop = self.sensor_loop()
            sensor_loop.read_all()
            sensor_loop.read_all()  # too soon to go out again, so nothing for the history either
        published = dict(self.published)
        self.assertEqual(recorded, [history.fields_of('thermistor.' + channel,
                                                      published['telemetry/thermistor/' + channel])
                                    for channel in ('AIN0', 'AIN1', 'AIN2')])
        self.assertEqual(list(recorded[0]), ['thermistor.AIN0.temperature_c', 'thermistor.AIN0.voltage_v',
                                             'thermistor.AIN0.resistance_ohm'])

    def test_every_adc_read_hands_its_thermistors_on(self):
        self.adc = FakeSensor(dict(ADC, AIN0=3280.0), I2C_ERROR)  # AIN0 just under the 3V3 rail, then a failed read
        handed = []
        sensor_loop = SensorLoop(self.pressure, self.light, self.adc, publish=lambda topic, payload: None,
                                 publish_every_s=5, on_thermistors=handed.append)
        sensor_loop.read_all()
        with self.assertLogs('pi_tracker.sensor_loop', 'ERROR'):
            sensor_loop.read_all()  # a failed read hands nothing on
        self.assertEqual(handed, [{
            'AIN0': None,
            'AIN1': thermistor.temperature_c(thermistor.resistance(ADC['AIN1'] / 1000)),
            'AIN2': thermistor.temperature_c(thermistor.resistance(ADC['AIN2'] / 1000)),
            'AIN3': thermistor.temperature_c(thermistor.resistance(ADC['AIN3'] / 1000))}])

    def test_no_thermistor_message_when_the_adc_read_fails(self):
        self.adc = FakeSensor(I2C_ERROR)
        with self.assertLogs('pi_tracker.sensor_loop', 'ERROR'):
            self.sensor_loop().read_all()
        self.assertEqual(self.published, [])


if __name__ == '__main__':
    unittest.main()

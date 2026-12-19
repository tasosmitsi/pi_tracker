import importlib.util
import json
import types
import unittest
from unittest import mock

from pi_tracker import alarm, bike_power, heater, settings

# telemetry.py publishes through pi_tracker/net/mqtt.py, which needs paho-mqtt.
HAVE_PAHO = importlib.util.find_spec('paho') is not None


class FakeClient:
    def __init__(self):
        self.published = []

    def is_connected(self):
        return True

    def publish(self, topic, payload, qos=0, retain=False):
        self.published.append((topic, payload))


class FakeOutput:
    """Like a gpiozero DigitalOutputDevice."""

    def __init__(self):
        self.value = 0

    def on(self):
        self.value = 1

    def off(self):
        self.value = 0


class FakePiJuice:
    """Every status call answers like the PiJuice library, or raises `error` when given one."""

    def __init__(self, error=None):
        def answer(*args):
            if error:
                raise error
            return {'data': 1, 'error': 'NO_ERROR'}
        self.status = types.SimpleNamespace(**{name: answer for name in (
            'GetStatus', 'GetChargeLevel', 'GetFaultStatus', 'GetButtonEvents', 'GetBatteryTemperature',
            'GetBatteryVoltage', 'GetBatteryCurrent', 'GetIoVoltage', 'GetIoCurrent')})


@unittest.skipUnless(HAVE_PAHO, 'paho-mqtt is not installed')
class TelemetryTest(unittest.TestCase):
    def setUp(self):
        from pi_tracker import telemetry
        self.telemetry = telemetry.telemetry
        self.post_bike_battery = telemetry.post_bike_battery
        self.saved = settings.current, alarm.current, heater.current, bike_power.current
        settings.current = settings.Settings(mqtt=settings.MqttSettings(client_id='bike1'))
        alarm.current = alarm.AlarmState()
        heater.current = None
        bike_power.current = None
        self.now = 1000.0
        self.client = FakeClient()
        self.no_modem = types.SimpleNamespace(modem=None)

    def tearDown(self):
        settings.current, alarm.current, heater.current, bike_power.current = self.saved

    def power(self, settle_s=0):
        return bike_power.BikePower(off_below_v=20, on_from_v=40, settle_s=settle_s, post_while_off_s=300,
                                    clock=lambda: self.now)

    @staticmethod
    def ina228(voltage_v):
        return types.SimpleNamespace(read_data=lambda: {'voltage_v': voltage_v})

    def test_without_a_modem_telemetry_still_goes_out(self):
        self.assertTrue(self.telemetry(self.client, self.no_modem, FakePiJuice()))
        topics = [topic for topic, payload in self.client.published]
        self.assertEqual(topics, ['bike1/telemetry/alarm_state', 'bike1/telemetry/modem',
                                  'bike1/telemetry/power_management'])
        self.assertEqual(json.loads(self.client.published[1][1]), {'present': False})

    def test_the_alarm_state_goes_out_even_when_the_pijuice_fails(self):
        with self.assertRaises(OSError):  # the GLib timer logs it and runs again
            self.telemetry(self.client, self.no_modem, FakePiJuice(OSError(121, 'Remote I/O error')))
        self.assertEqual(self.client.published[0], ('bike1/telemetry/alarm_state', 0))

    def test_the_heater_state_goes_out_before_the_pijuice_is_read(self):
        relay, fet = types.SimpleNamespace(value=1), types.SimpleNamespace(value=0)
        heater.current = heater.SaddleHeater(relay, fet)
        with self.assertRaises(OSError):
            self.telemetry(self.client, self.no_modem, FakePiJuice(OSError(121, 'Remote I/O error')))
        self.assertEqual(self.client.published[1], ('bike1/telemetry/heater', '{"relay": 1, "fet": 0, "thermostat": 0, "paused": 0}'))

    def test_the_thermostat_posts_its_problems_on_errors_and_keeps_its_timer(self):
        from pi_tracker.telemetry import run_thermostat
        problems = [None, "Saddle heater: AIN0 open or shorted. FET off until it reads again"]
        saddle = types.SimpleNamespace(tick=lambda: problems.pop(0))
        self.assertTrue(run_thermostat(self.client, saddle))
        self.assertEqual(self.client.published, [])
        self.assertTrue(run_thermostat(self.client, saddle))
        self.assertEqual(self.client.published, [('bike1/errors', "Saddle heater: AIN0 open or shorted. FET off until it reads again")])

    def test_the_bike_battery_is_published_rounded(self):
        ina228 = types.SimpleNamespace(read_data=lambda: {'voltage_v': 52.00048828125, 'current_a': -3.0001953125})
        self.assertTrue(self.post_bike_battery(self.client, ina228, self.power(settle_s=3)))
        self.assertEqual(self.client.published, [('bike1/telemetry/bike_battery', mock.ANY)])
        self.assertEqual(json.loads(self.client.published[0][1]), {'voltage_v': 52.0005, 'current_a': -3.0002})


    def test_bike_battery_off_pauses_the_heater_and_little_goes_out(self):
        heater.current = heater.SaddleHeater(FakeOutput(), FakeOutput())
        heater.current.thermostat_on()
        power = self.power()
        with self.assertLogs('pi_tracker.bike_power', 'INFO'):
            self.post_bike_battery(self.client, self.ina228(52.0), power)
            self.post_bike_battery(self.client, self.ina228(0.0), power)
        for _ in range(5):
            self.now += 1
            self.assertTrue(self.post_bike_battery(self.client, self.ina228(0.0), power))
        self.now += 300
        self.post_bike_battery(self.client, self.ina228(0.0), power)
        self.assertEqual(self.client.published, [
            ('bike1/telemetry/bike_battery', '{"voltage_v": 52.0}'),
            ('bike1/telemetry/heater', '{"relay": 1, "fet": 0, "thermostat": 1, "paused": 0}'),
            ('bike1/telemetry/bike_battery', '{"voltage_v": 0.0}'),
            ('bike1/telemetry/heater', '{"relay": 0, "fet": 0, "thermostat": 1, "paused": 1}'),
            ('bike1/telemetry/bike_battery', '{"voltage_v": 0.0}'),  # 5 minutes on
        ])

    def test_bike_battery_back_heater_on_carries_on(self):
        heater.current = heater.SaddleHeater(FakeOutput(), FakeOutput())
        heater.current.thermostat_on()
        power = self.power()
        with self.assertLogs('pi_tracker.bike_power', 'INFO'):
            self.post_bike_battery(self.client, self.ina228(0.0), power)
            self.post_bike_battery(self.client, self.ina228(52.0), power)
        self.assertEqual(self.client.published[-1],
                         ('bike1/telemetry/heater', '{"relay": 1, "fet": 0, "thermostat": 1, "paused": 0}'))

    def test_without_a_heater_the_bike_battery_still_goes_off_and_on(self):
        power = self.power()
        with self.assertLogs('pi_tracker.bike_power', 'INFO'):
            self.post_bike_battery(self.client, self.ina228(0.0), power)
            self.post_bike_battery(self.client, self.ina228(52.0), power)
        self.assertEqual(self.client.published, [('bike1/telemetry/bike_battery', '{"voltage_v": 0.0}'),
                                                 ('bike1/telemetry/bike_battery', '{"voltage_v": 52.0}')])

    def test_while_the_bike_battery_is_off_telemetry_leaves_the_heater_out(self):
        heater.current = heater.SaddleHeater(FakeOutput(), FakeOutput())
        bike_power.current = self.power()
        with self.assertLogs('pi_tracker.bike_power', 'INFO'):
            bike_power.current.update(0.0)
        self.telemetry(self.client, self.no_modem, FakePiJuice())
        self.assertEqual([topic for topic, payload in self.client.published], [
            'bike1/telemetry/alarm_state', 'bike1/telemetry/modem', 'bike1/telemetry/power_management'])


if __name__ == '__main__':
    unittest.main()

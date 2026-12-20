import importlib.util
import json
import types
import unittest
from unittest import mock

from pi_tracker import alarm, bike_power, heater, history, settings

# telemetry.py publishes through pi_tracker/net/mqtt.py, which needs paho-mqtt.
HAVE_PAHO = importlib.util.find_spec('paho') is not None


class FakeClient:
    def __init__(self):
        self.published = []
        self.connected = True

    def is_connected(self):
        return self.connected

    def publish(self, topic, payload, qos=0, retain=False):
        self.published.append((topic, payload))
        return types.SimpleNamespace(rc=0)  # paho's MQTT_ERR_SUCCESS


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
        self.calls = []

        def answer(name):
            def call(*args):
                self.calls.append(name)
                if error:
                    raise error
                return {'data': 1, 'error': 'NO_ERROR'}
            return call
        self.status = types.SimpleNamespace(**{name: answer(name) for name in (
            'GetStatus', 'GetChargeLevel', 'GetFaultStatus', 'GetButtonEvents', 'GetBatteryTemperature',
            'GetBatteryVoltage', 'GetBatteryCurrent', 'GetIoVoltage', 'GetIoCurrent')})


class FakeKeeper:
    """Like a History: what record() got, how often back_online() ran, and wanted() as given."""

    def __init__(self, wanted=()):
        self.records = []
        self.sent = 0
        self._wanted = list(wanted)

    def wanted(self):
        return self._wanted

    def record(self, values):
        self.records.append(values)

    def back_online(self, mqtt_client):
        self.sent += 1


@unittest.skipUnless(HAVE_PAHO, 'paho-mqtt is not installed')
class TelemetryTest(unittest.TestCase):
    def setUp(self):
        from pi_tracker import telemetry
        self.telemetry = telemetry.telemetry
        self.post_bike_battery = telemetry.post_bike_battery
        self.saved = settings.current, alarm.current, heater.current, bike_power.current, history.current
        settings.current = settings.Settings(mqtt=settings.MqttSettings(client_id='bike1'))
        alarm.current = alarm.AlarmState()
        heater.current = None
        bike_power.current = None
        history.current = None
        self.now = 1000.0
        self.client = FakeClient()
        self.no_modem = types.SimpleNamespace(modem=None)

    def tearDown(self):
        settings.current, alarm.current, heater.current, bike_power.current, history.current = self.saved

    def power(self, settle_s=0):
        return bike_power.BikePower(off_below_v=20, on_from_v=40, settle_s=settle_s, post_while_off_s=300,
                                    clock=lambda: self.now)

    @staticmethod
    def ina228(voltage_v):
        return types.SimpleNamespace(read_data=lambda: {'voltage_v': voltage_v})

    def keeper(self, fields=('power_management.battery_current',)):
        """A History with an outage memory of `fields`, past its start-up grace, as history.current."""
        clock = [0.0]
        history.current = history.History(outage=history.OutageMemory(fields), clock=lambda: clock[0],
                                          online=self.client.is_connected)
        clock[0] = history.STARTUP_GRACE_S
        return history.current

    def test_offline_only_the_fields_the_history_keeps_are_read(self):
        self.keeper(('power_management.battery_current', 'power_management.io_current', 'alarm_state'))
        pijuice = FakePiJuice()
        self.client.connected = False
        with self.assertLogs('pi_tracker.history', 'INFO'):
            self.assertTrue(self.telemetry(self.client, self.no_modem, pijuice))
        self.assertEqual(pijuice.calls, ['GetBatteryCurrent', 'GetIoCurrent'])
        self.assertEqual(self.client.published, [])

    def test_back_online_the_outage_goes_out_before_the_round(self):
        self.keeper(('power_management.battery_current', 'alarm_state'))
        self.client.connected = False
        with self.assertLogs('pi_tracker.history', 'INFO'):
            self.telemetry(self.client, self.no_modem, FakePiJuice())
            alarm.current.arm()
            self.telemetry(self.client, self.no_modem, FakePiJuice())
            self.client.connected = True
            self.telemetry(self.client, self.no_modem, FakePiJuice())
        topics = [topic for topic, _ in self.client.published]
        self.assertEqual(topics[:2], ['bike1/history', 'bike1/telemetry/alarm_state'])
        readings = json.loads(self.client.published[0][1])['readings']
        self.assertEqual([{key: value for key, value in reading.items() if key != 'time'} for reading in readings], [
            {'power_management.battery_current': 1, 'alarm_state': 0},
            {'power_management.battery_current': 1, 'alarm_state': 1}])

    def test_offline_a_failed_pijuice_read_is_kept_as_null_and_logged_once(self):
        self.keeper(('power_management.battery_current', 'alarm_state'))
        self.client.connected = False
        with self.assertLogs('pi_tracker', 'INFO') as logs:
            for _ in range(3):
                self.assertTrue(self.telemetry(self.client, self.no_modem, FakePiJuice(OSError(121, 'Remote I/O error'))))
        errors = [line for line in logs.output if line.startswith('ERROR')]
        self.assertEqual(len(errors), 1)
        self.assertIn('Reading power_management for the history failed', errors[0])
        self.client.connected = True
        with self.assertLogs('pi_tracker', 'INFO'):
            self.telemetry(self.client, self.no_modem, FakePiJuice())
        readings = json.loads(self.client.published[0][1])['readings']
        self.assertEqual([reading['power_management.battery_current'] for reading in readings], [None, None, None])
        self.assertEqual([reading['alarm_state'] for reading in readings], [0, 0, 0])

    def test_offline_the_bike_battery_and_the_thermistors_are_not_read_by_the_round(self):
        history.current = FakeKeeper(wanted=['bike_battery.current_a', 'thermistor.AIN0.temperature_c'])
        pijuice = FakePiJuice()
        self.client.connected = False
        self.telemetry(self.client, self.no_modem, pijuice)
        self.assertEqual(pijuice.calls, [])
        self.assertEqual(history.current.records, [])  # they're kept as they go out, on their own

    def test_offline_the_heater_is_read_only_while_the_bike_battery_may_be_on(self):
        heater.current = heater.SaddleHeater(FakeOutput(), FakeOutput())
        history.current = FakeKeeper(wanted=['alarm_state', 'heater.relay'])
        self.client.connected = False
        self.telemetry(self.client, self.no_modem, FakePiJuice())
        bike_power.current = self.power()
        with self.assertLogs('pi_tracker.bike_power', 'INFO'):
            bike_power.current.update(0.0)
        self.telemetry(self.client, self.no_modem, FakePiJuice())
        self.assertEqual(history.current.records, [{'alarm_state': 0, 'heater.relay': 0}, {'alarm_state': 0}])

    def test_online_the_round_goes_to_the_history_as_one_reading(self):
        heater.current = heater.SaddleHeater(FakeOutput(), FakeOutput())
        history.current = FakeKeeper()
        self.telemetry(self.client, self.no_modem, FakePiJuice())
        self.assertEqual(history.current.sent, 1)
        self.assertEqual(history.current.records, [dict(
            {'alarm_state': 0, 'heater.relay': 0, 'heater.fet': 0, 'heater.thermostat': 0, 'heater.paused': 0,
             'modem.present': False},
            **{'power_management.' + key: 1 for key in ('status', 'charge_level', 'fault_status', 'button_events',
                                                        'battery_temperature', 'battery_voltage', 'battery_current',
                                                        'io_voltage', 'io_current')})])

    def test_a_failed_read_still_hands_the_history_what_went_out_before_it(self):
        history.current = FakeKeeper()
        with self.assertRaises(OSError):
            self.telemetry(self.client, self.no_modem, FakePiJuice(OSError(121, 'Remote I/O error')))
        self.assertEqual(history.current.records, [{'alarm_state': 0, 'modem.present': False}])

    def test_without_a_history_offline_telemetry_reads_everything_as_before(self):
        pijuice = FakePiJuice()
        self.client.connected = False
        self.telemetry(self.client, self.no_modem, pijuice)
        self.assertEqual(len(pijuice.calls), 9)
        self.assertEqual(self.client.published, [])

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

    def test_the_bike_battery_and_a_heater_change_go_to_the_history_as_they_go_out(self):
        heater.current = heater.SaddleHeater(FakeOutput(), FakeOutput())
        history.current = FakeKeeper()
        power = self.power()
        with self.assertLogs('pi_tracker.bike_power', 'INFO'):
            self.post_bike_battery(self.client, self.ina228(52.0), power)
            self.post_bike_battery(self.client, self.ina228(0.0), power)
        self.now += 1
        self.post_bike_battery(self.client, self.ina228(0.0), power)  # off: goes out only every 5 minutes
        self.assertEqual(history.current.records, [
            {'bike_battery.voltage_v': 52.0},
            {'heater.relay': 0, 'heater.fet': 0, 'heater.thermostat': 0, 'heater.paused': 0},
            {'bike_battery.voltage_v': 0.0},
            {'heater.relay': 0, 'heater.fet': 0, 'heater.thermostat': 0, 'heater.paused': 1}])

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


@unittest.skipUnless(HAVE_PAHO, 'paho-mqtt is not installed')
class FieldsTest(unittest.TestCase):
    """read_fields(): what the history keeps, by name."""

    def setUp(self):
        from pi_tracker import telemetry
        self.telemetry = telemetry
        self.saved = alarm.current, heater.current
        alarm.current = alarm.AlarmState()
        heater.current = None
        self.no_modem = types.SimpleNamespace(modem=None)

    def tearDown(self):
        alarm.current, heater.current = self.saved

    def read(self, *names, pijuice=None):
        return self.telemetry.read_fields(names, self.no_modem, pijuice or FakePiJuice())

    def test_each_source_is_read_once_and_the_names_keep_their_order(self):
        pijuice = FakePiJuice()
        values = self.read('power_management.io_current', 'alarm_state', 'power_management.battery_voltage',
                           pijuice=pijuice)
        self.assertEqual(list(values.items()), [('power_management.io_current', 1), ('alarm_state', 0),
                                                ('power_management.battery_voltage', 1)])
        self.assertEqual(pijuice.calls, ['GetIoCurrent', 'GetBatteryVoltage'])

    def test_the_heater_and_the_modem(self):
        self.assertEqual(self.read('heater.relay', 'modem.present', 'modem.signal_quality'),
                         {'heater.relay': None, 'modem.present': False, 'modem.signal_quality': None})
        heater.current = heater.SaddleHeater(FakeOutput(), FakeOutput())
        heater.current.switch_relay(True)
        self.assertEqual(self.read('heater.relay'), {'heater.relay': 1})

    def test_a_field_the_round_doesnt_send_is_none(self):
        self.assertEqual(self.read('bike_battery.current_a', 'thermistor.AIN0.temperature_c'),
                         {'bike_battery.current_a': None, 'thermistor.AIN0.temperature_c': None})

    def test_every_field_the_producers_give_has_a_name(self):
        from tests.test_ina228 import FakeINA228
        from tests.test_modem import FakeModem
        from tests.test_nmea import FIX
        from pi_tracker.net import modem as modem_module
        from pi_tracker.sensors.ina228 import INA228
        from pi_tracker.tracking import gps
        fake_mm = types.SimpleNamespace(ModemPowerState=types.SimpleNamespace(get_string=lambda state: 'on'))
        with mock.patch.object(modem_module, 'ModemManager', fake_mm):
            modem_keys = modem_module.get_modem_stats_sync(FakeModem())
        produced = (['alarm_state']
                    + ['power_management.' + key for key in self.telemetry.get_power_management_stats_sync(FakePiJuice())]
                    + ['modem.' + key for key in modem_keys]
                    + ['heater.' + key for key in heater.SaddleHeater(FakeOutput(), FakeOutput()).state()]
                    + ['bike_battery.' + key for key in INA228(FakeINA228(), 0x45, sleep=lambda s: None).read_data()]
                    + [f'thermistor.AIN{n}.{key}' for n in range(4) for key in ('temperature_c', 'voltage_v', 'resistance_ohm')]
                    + ['gps.' + key for key in gps.Gps(None, None).message(FIX) if key not in ('cell', 'in_view')])
        self.assertEqual(sorted(produced), sorted(self.telemetry.FIELDS))


@unittest.skipUnless(HAVE_PAHO, 'paho-mqtt is not installed')
class PiJuiceUsedTest(unittest.TestCase):
    """Telemetry's PiJuice reads count for the button: armed, it reads the PiJuice only when nothing else has."""

    def setUp(self):
        from pi_tracker import button, telemetry
        self.telemetry = telemetry
        self.addCleanup(setattr, button, 'current', button.current)
        self.used = []
        button.current = types.SimpleNamespace(used=lambda: self.used.append(True))

    def test_a_read_the_pijuice_answered_counts(self):
        self.telemetry.get_power_management_stats_sync(FakePiJuice(), ('battery_current',))
        self.assertEqual(self.used, [True])

    def test_one_it_didnt_answer_doesnt(self):
        pijuice = FakePiJuice()
        pijuice.status.GetBatteryCurrent = lambda: {'error': 'COMMUNICATION_ERROR'}
        self.telemetry.get_power_management_stats_sync(pijuice, ('battery_current',))
        self.assertEqual(self.used, [])

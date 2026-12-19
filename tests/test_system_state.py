import types
import unittest
from unittest import mock

from pi_tracker import alarm, bike_power, system_state


class NowTest(unittest.TestCase):
    def setUp(self):
        self.addCleanup(setattr, system_state, 'mqtt_client', system_state.mqtt_client)
        self.addCleanup(setattr, alarm, 'current', alarm.current)
        self.addCleanup(setattr, bike_power, 'current', bike_power.current)
        alarm.current = alarm.AlarmState()
        bike_power.current = bike_power.BikePower(off_below_v=20, on_from_v=40, settle_s=0, post_while_off_s=300)
        self.connected = True
        system_state.mqtt_client = types.SimpleNamespace(is_connected=lambda: self.connected)

    def test_each_factor(self):
        self.assertEqual(system_state.now(), {'alarm': 'disarmed', 'link': 'online', 'bike_battery': 'unknown'})
        alarm.current.arm()
        self.connected = False
        with self.assertLogs('pi_tracker.bike_power', 'INFO'):
            bike_power.current.update(52.0)
        self.assertEqual(system_state.now(), {'alarm': 'armed', 'link': 'offline', 'bike_battery': 'on'})
        with self.assertLogs('pi_tracker.bike_power', 'INFO'):
            bike_power.current.update(0.0)
        self.assertEqual(system_state.now()['bike_battery'], 'off')

    def test_an_alarm_state_without_a_name_shows_its_number(self):
        with mock.patch.object(alarm.current, '_state', 2):
            self.assertEqual(system_state.now()['alarm'], '2')
        with mock.patch.object(alarm.current, '_state', 3):
            self.assertEqual(system_state.now()['alarm'], 'panic')

    def test_before_main_sets_things_up(self):
        alarm.current = bike_power.current = system_state.mqtt_client = None
        self.assertEqual(system_state.now(), {'alarm': 'unknown', 'link': 'offline', 'bike_battery': 'unknown'})
        self.assertFalse(system_state.online())


if __name__ == '__main__':
    unittest.main()

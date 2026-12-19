import importlib.util
import json
import os
import tempfile
import unittest
from unittest import mock

from pi_tracker import alarm, heater

# SaddleHeater.open() makes gpiozero devices; the rest is tested with fakes.
HAVE_GPIOZERO = importlib.util.find_spec('gpiozero') is not None


class FakeOutput:
    """Like a gpiozero DigitalOutputDevice. Adds what's done to it to `calls`, shared by both."""

    def __init__(self, name, calls, fails=False):
        self.name = name
        self.calls = calls
        self.fails = fails  # switching raises, like an lgpio error
        self.value = 0

    def on(self):
        self._switch(1)

    def off(self):
        self._switch(0)

    def close(self):
        self.calls.append(self.name + ' close')

    def _switch(self, value):
        self.calls.append('%s %s' % (self.name, 'on' if value else 'off'))
        if self.fails:
            raise OSError(5, 'Input/output error')
        self.value = value


class SwitchingTest(unittest.TestCase):
    def setUp(self):
        self.calls = []
        self.relay = FakeOutput('relay', self.calls)
        self.fet = FakeOutput('fet', self.calls)
        self.heater = heater.SaddleHeater(self.relay, self.fet)

    def test_each_switches_on_its_own(self):
        self.heater.switch_relay(True)
        self.assertEqual(self.heater.state(), {'relay': 1, 'fet': 0, 'thermostat': 0, 'paused': 0})
        self.heater.switch_fet(True)
        self.assertEqual(self.heater.state(), {'relay': 1, 'fet': 1, 'thermostat': 0, 'paused': 0})
        self.heater.switch_fet(False)
        self.assertEqual(self.heater.state(), {'relay': 1, 'fet': 0, 'thermostat': 0, 'paused': 0})

    def test_relay_off_switches_the_fet_off_first(self):
        # So the relay never breaks the heater's current
        self.heater.switch_relay(True)
        self.heater.switch_fet(True)
        del self.calls[:]
        self.heater.switch_relay(False)
        self.assertEqual(self.calls, ['fet off', 'relay off'])
        self.assertEqual(self.heater.state(), {'relay': 0, 'fet': 0, 'thermostat': 0, 'paused': 0})

    def test_the_relay_goes_off_even_when_the_fet_fails(self):
        self.heater.switch_relay(True)
        self.fet.fails = True
        with self.assertRaises(OSError):
            self.heater.switch_relay(False)
        self.assertEqual(self.relay.value, 0)

    def test_closing_switches_both_off_then_lets_the_pins_go(self):
        self.heater.switch_relay(True)
        self.heater.switch_fet(True)
        del self.calls[:]
        self.heater.close()
        self.assertEqual(self.calls, ['fet off', 'relay off', 'fet close', 'relay close'])

    def test_the_pins_are_let_go_even_when_switching_off_fails(self):
        self.heater.switch_relay(True)
        self.fet.fails = True
        with self.assertRaises(OSError):
            self.heater.close()
        self.assertEqual(self.relay.value, 0)
        self.assertEqual(self.calls[-2:], ['fet close', 'relay close'])


class FakeClock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class ThermostatTest(unittest.TestCase):
    def setUp(self):
        self.calls = []
        self.relay = FakeOutput('relay', self.calls)
        self.fet = FakeOutput('fet', self.calls)
        self.clock = FakeClock()
        self.heater = heater.SaddleHeater(self.relay, self.fet, setpoint_c=45.0, hysteresis_c=1.0, cutoff_c=55.0,
                                          clock=self.clock)

    def step(self, **readings):
        """New readings from the sensor loop, then a tick; returns what the tick reported."""
        self.heater.update_readings(readings)
        return self.heater.tick()

    def test_heater_on_switches_the_relay_on_and_the_fet_follows_the_hottest(self):
        self.heater.thermostat_on()
        self.assertEqual(self.heater.state(), {'relay': 1, 'fet': 0, 'thermostat': 1, 'paused': 0})
        self.step(AIN0=30.0, AIN3=40.0)
        self.assertEqual(self.fet.value, 1)
        self.step(AIN0=45.0, AIN3=40.0)   # the hottest reaches the setpoint
        self.assertEqual(self.fet.value, 0)
        self.step(AIN0=44.5, AIN3=40.0)   # within the hysteresis: stays off
        self.assertEqual(self.fet.value, 0)
        self.step(AIN0=44.0, AIN3=40.0)   # 1 °C under: on again
        self.assertEqual(self.fet.value, 1)
        self.step(AIN0=44.5, AIN3=40.0)   # within the hysteresis: stays on
        self.assertEqual(self.fet.value, 1)

    def test_the_fet_is_only_switched_when_it_changes(self):
        self.heater.thermostat_on()
        for _ in range(3):
            self.step(AIN3=40.0)
        self.assertEqual(self.calls, ['relay on', 'fet on'])

    def test_heater_off_ends_it_fet_first(self):
        self.heater.thermostat_on()
        self.step(AIN3=40.0)
        del self.calls[:]
        self.heater.thermostat_off()
        self.assertEqual(self.calls, ['fet off', 'relay off'])
        self.step(AIN3=40.0)
        self.assertEqual(self.heater.state(), {'relay': 0, 'fet': 0, 'thermostat': 0, 'paused': 0})

    def test_nothing_is_switched_before_heater_on(self):
        self.step(AIN3=40.0)
        self.assertEqual(self.calls, [])

    def test_old_readings_switch_the_fet_off_and_are_reported_once(self):
        self.heater.thermostat_on()
        self.step(AIN3=40.0)
        self.clock.now += heater.STALE_S + 1
        with self.assertLogs('pi_tracker.heater', 'WARNING'):
            self.assertIn('no thermistor readings', self.heater.tick())
        self.assertEqual(self.fet.value, 0)
        self.assertIsNone(self.heater.tick())
        self.assertEqual(self.relay.value, 1)  # ready for when the readings are back
        self.step(AIN3=40.0)
        self.assertEqual(self.fet.value, 1)

    def test_without_any_readings_the_fet_stays_off(self):
        self.heater.thermostat_on()
        with self.assertLogs('pi_tracker.heater', 'WARNING'):
            self.assertIn('no thermistor readings', self.heater.tick())
        self.assertEqual(self.fet.value, 0)

    def test_an_open_or_shorted_thermistor_switches_the_fet_off(self):
        # It might be the hottest spot
        self.heater.thermostat_on()
        self.step(AIN0=30.0, AIN3=40.0)
        with self.assertLogs('pi_tracker.heater', 'WARNING'):
            self.assertIn('AIN0 open or shorted', self.step(AIN0=None, AIN3=40.0))
        self.assertEqual(self.fet.value, 0)

    def test_the_cut_off_switches_both_off_and_ends_the_thermostat(self):
        self.heater.thermostat_on()
        self.step(AIN3=40.0)
        del self.calls[:]
        with self.assertLogs('pi_tracker.heater', 'WARNING'):
            self.assertIn('cut off: AIN1 at 55.0 °C', self.step(AIN1=55.0, AIN3=40.0))
        self.assertEqual(self.calls, ['fet off', 'relay off'])
        self.assertEqual(self.heater.state(), {'relay': 0, 'fet': 0, 'thermostat': 0, 'paused': 0})
        self.assertIsNone(self.step(AIN1=56.0, AIN3=40.0))  # all off: nothing more to do or say

    def test_the_cut_off_also_watches_a_heater_switched_by_hand(self):
        self.heater.switch_relay(True)
        self.heater.switch_fet(True)
        with self.assertLogs('pi_tracker.heater', 'WARNING'):
            self.assertIn('cut off', self.step(AIN3=60.0))
        self.assertEqual(self.heater.state(), {'relay': 0, 'fet': 0, 'thermostat': 0, 'paused': 0})

    def test_the_cut_off_counts_a_hot_reading_while_another_is_broken(self):
        self.heater.switch_relay(True)
        with self.assertLogs('pi_tracker.heater', 'WARNING'):
            self.assertIn('cut off', self.step(AIN0=None, AIN3=60.0))
        self.assertEqual(self.relay.value, 0)

    def test_a_command_by_hand_ends_the_thermostat_and_takes_the_fet_off(self):
        self.heater.thermostat_on()
        self.step(AIN3=40.0)
        self.heater.switch_relay(True)
        self.assertEqual(self.heater.state(), {'relay': 1, 'fet': 0, 'thermostat': 0, 'paused': 0})
        self.step(AIN3=40.0)  # the thermostat doesn't switch it on again
        self.assertEqual(self.fet.value, 0)

    def test_once_closed_tick_does_nothing(self):
        self.heater.thermostat_on()
        self.heater.close()
        del self.calls[:]
        self.assertIsNone(self.step(AIN3=60.0))
        self.assertEqual(self.calls, [])


class PauseTest(unittest.TestCase):
    """The bike battery goes off and comes back: pause() and resume()."""

    def setUp(self):
        self.calls = []
        self.relay = FakeOutput('relay', self.calls)
        self.fet = FakeOutput('fet', self.calls)
        self.clock = FakeClock()
        self.heater = heater.SaddleHeater(self.relay, self.fet, clock=self.clock)

    def step(self, **readings):
        self.heater.update_readings(readings)
        return self.heater.tick()

    def test_pause_switches_the_fet_then_the_relay_off_and_keeps_heater_on(self):
        self.heater.thermostat_on()
        self.step(AIN3=40.0)
        del self.calls[:]
        self.heater.pause()
        self.assertEqual(self.calls, ['fet off', 'relay off'])
        self.assertEqual(self.heater.state(), {'relay': 0, 'fet': 0, 'thermostat': 1, 'paused': 1})

    def test_while_paused_the_thermostat_switches_and_reports_nothing(self):
        self.heater.thermostat_on()
        self.heater.pause()
        del self.calls[:]
        self.assertIsNone(self.step(AIN3=40.0))
        self.clock.now += heater.STALE_S + 1
        self.assertIsNone(self.heater.tick())
        self.assertEqual(self.calls, [])

    def test_resume_carries_heater_on_on_once_fresh_readings_come(self):
        self.heater.thermostat_on()
        self.step(AIN3=40.0)
        self.heater.pause()
        self.clock.now += 600  # the readings from before the pause are old
        del self.calls[:]
        self.heater.resume()
        self.assertEqual(self.calls, ['relay on'])
        self.assertEqual(self.heater.state(), {'relay': 1, 'fet': 0, 'thermostat': 1, 'paused': 0})
        self.clock.now += 1
        self.assertIsNone(self.heater.tick())  # waits for the sensor loop, without a report
        self.assertEqual(self.fet.value, 0)
        self.assertIsNone(self.step(AIN3=40.0))
        self.assertEqual(self.fet.value, 1)

    def test_after_resume_missing_readings_are_reported_after_stale_s(self):
        self.heater.thermostat_on()
        self.heater.pause()
        self.heater.resume()
        self.clock.now += heater.STALE_S + 1
        with self.assertLogs('pi_tracker.heater', 'WARNING'):
            self.assertIn('no thermistor readings', self.heater.tick())

    def test_heater_on_while_paused_waits_for_resume(self):
        self.heater.pause()
        del self.calls[:]
        self.heater.thermostat_on()
        self.assertEqual(self.calls, [])
        self.assertEqual(self.heater.state(), {'relay': 0, 'fet': 0, 'thermostat': 1, 'paused': 1})
        self.heater.resume()
        self.assertEqual(self.calls, ['relay on'])

    def test_heater_off_while_paused_is_kept_too(self):
        self.heater.thermostat_on()
        self.heater.pause()
        self.heater.thermostat_off()
        del self.calls[:]
        self.heater.resume()
        self.assertEqual(self.calls, [])
        self.assertEqual(self.heater.state(), {'relay': 0, 'fet': 0, 'thermostat': 0, 'paused': 0})

    def test_switching_on_by_hand_is_refused_while_paused(self):
        self.heater.thermostat_on()
        self.heater.pause()
        del self.calls[:]
        for switch in (self.heater.switch_relay, self.heater.switch_fet):
            with self.assertRaises(heater.Paused):
                switch(True)
        self.assertEqual(self.calls, [])
        self.assertEqual(self.heater.state(), {'relay': 0, 'fet': 0, 'thermostat': 1, 'paused': 1})  # heater_on kept

    def test_switching_off_by_hand_while_paused_ends_heater_on(self):
        self.heater.thermostat_on()
        self.heater.pause()
        self.heater.switch_relay(False)
        self.heater.resume()
        self.assertEqual(self.heater.state(), {'relay': 0, 'fet': 0, 'thermostat': 0, 'paused': 0})

    def test_switching_by_hand_is_not_kept_across_a_pause(self):
        self.heater.switch_relay(True)
        self.heater.switch_fet(True)
        self.heater.pause()
        self.heater.resume()
        self.assertEqual(self.heater.state(), {'relay': 0, 'fet': 0, 'thermostat': 0, 'paused': 0})

    def test_a_pause_that_failed_is_tried_again_on_the_next_tick(self):
        self.heater.switch_relay(True)
        self.heater.switch_fet(True)
        self.fet.fails = True
        with self.assertRaises(OSError):
            self.heater.pause()
        self.assertEqual((self.relay.value, self.fet.value), (0, 1))  # the relay went off anyway
        self.fet.fails = False
        self.assertIsNone(self.heater.tick())
        self.assertEqual(self.fet.value, 0)

    def test_resume_without_a_pause_does_nothing(self):
        self.heater.thermostat_on()
        del self.calls[:]
        self.heater.resume()
        self.assertEqual(self.calls, [])

    def test_once_closed_pause_and_resume_do_nothing(self):
        self.heater.thermostat_on()
        self.heater.close()
        del self.calls[:]
        self.heater.pause()
        self.heater.resume()
        self.assertEqual(self.calls, [])


class AlarmPauseTest(unittest.TestCase):
    """The alarm is armed and disarmed: follow_alarm(), and tick() as a fallback."""

    def setUp(self):
        self.calls = []
        self.relay = FakeOutput('relay', self.calls)
        self.fet = FakeOutput('fet', self.calls)
        self.clock = FakeClock()
        self.armed = False
        self.heater = heater.SaddleHeater(self.relay, self.fet, clock=self.clock, armed=lambda: self.armed)

    def step(self, **readings):
        self.heater.update_readings(readings)
        return self.heater.tick()

    def arm(self, armed=True):
        self.armed = armed
        self.heater.follow_alarm()

    def test_arming_switches_the_fet_then_the_relay_off_and_keeps_heater_on(self):
        self.heater.thermostat_on()
        self.step(AIN3=40.0)
        self.assertEqual((self.relay.value, self.fet.value), (1, 1))
        del self.calls[:]
        with self.assertLogs('pi_tracker.heater', 'INFO') as logs:
            self.arm()
        self.assertEqual(self.calls, ['fet off', 'relay off'])
        self.assertIn('paused while the alarm is armed', logs.output[-1])
        self.assertEqual(self.heater.state(), {'relay': 0, 'fet': 0, 'thermostat': 1, 'paused': 1})

    def test_disarming_carries_heater_on_on_once_fresh_readings_come(self):
        self.heater.thermostat_on()
        self.arm()
        self.clock.now += 600
        del self.calls[:]
        with self.assertLogs('pi_tracker.heater', 'INFO') as logs:
            self.arm(False)
        self.assertIn('the alarm is disarmed, no longer paused', logs.output[-1])
        self.assertEqual(self.calls, ['relay on'])
        self.assertEqual(self.heater.state(), {'relay': 1, 'fet': 0, 'thermostat': 1, 'paused': 0})
        self.clock.now += 1
        self.assertIsNone(self.heater.tick())  # waits for the sensor loop, without a report
        self.assertIsNone(self.step(AIN3=40.0))
        self.assertEqual(self.fet.value, 1)

    def test_while_armed_the_thermostat_switches_nothing(self):
        self.heater.thermostat_on()
        self.arm()
        del self.calls[:]
        self.assertIsNone(self.step(AIN3=40.0))
        self.assertEqual(self.calls, [])

    def test_tick_follows_the_alarm_too(self):
        # Should the alarm change without follow_alarm(), the thermostat catches it within a tick
        self.heater.thermostat_on()
        self.step(AIN3=40.0)
        self.armed = True
        del self.calls[:]
        with self.assertLogs('pi_tracker.heater', 'INFO'):
            self.assertIsNone(self.step(AIN3=40.0))
        self.assertEqual(self.calls, ['fet off', 'relay off'])
        self.armed = False
        with self.assertLogs('pi_tracker.heater', 'INFO') as logs:
            self.heater.tick()
        self.assertIn('no longer paused', logs.output[0])
        self.assertEqual(self.relay.value, 1)

    def test_heater_on_while_armed_waits_for_the_disarm(self):
        self.arm()
        del self.calls[:]
        self.heater.thermostat_on()
        self.assertEqual(self.calls, [])
        self.assertEqual(self.heater.state(), {'relay': 0, 'fet': 0, 'thermostat': 1, 'paused': 1})
        self.arm(False)
        self.assertEqual(self.calls, ['relay on'])

    def test_switching_on_by_hand_is_refused_while_armed(self):
        self.arm()
        for switch in (self.heater.switch_relay, self.heater.switch_fet):
            with self.assertRaisesRegex(heater.Paused, r"^the alarm is armed, so nothing is switched on by hand\. "
                                        r"heater_on works: it starts once the alarm is disarmed$"):
                switch(True)
        self.heater.switch_relay(False)  # off works

    def test_both_pauses_must_end_before_it_carries_on(self):
        self.heater.thermostat_on()
        self.heater.pause()  # the bike battery is off
        self.arm()
        with self.assertRaisesRegex(heater.Paused, r"^the bike battery is off and the alarm is armed, .* starts once "
                                    r"the bike battery is back and the alarm is disarmed$"):
            self.heater.switch_relay(True)
        del self.calls[:]
        with self.assertLogs('pi_tracker.heater', 'INFO') as logs:
            self.arm(False)
        self.assertIn('still paused while the bike battery is off', logs.output[-1])
        self.assertEqual(self.calls, [])
        self.assertEqual(self.heater.paused_while(), 'the bike battery is off')
        self.heater.resume()
        self.assertEqual(self.calls, ['relay on'])
        self.assertIsNone(self.heater.paused_while())

    def test_the_bike_battery_back_while_armed_changes_nothing(self):
        self.heater.thermostat_on()
        self.arm()
        self.heater.pause()
        del self.calls[:]
        self.heater.resume()
        self.assertEqual(self.calls, [])
        self.assertEqual(self.heater.paused_while(), 'the alarm is armed')
        self.arm(False)
        self.assertEqual(self.calls, ['relay on'])

    def test_made_while_armed_it_starts_paused(self):
        self.armed = True
        saddle = heater.SaddleHeater(self.relay, self.fet, clock=self.clock, armed=lambda: self.armed)
        self.assertEqual(saddle.state()['paused'], 1)
        saddle.thermostat_on()
        self.assertEqual(self.calls, [])

    def test_restored_while_armed_it_waits_for_the_disarm(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = os.path.join(directory.name, heater.FILE_NAME)
        heater.SaddleHeater(FakeOutput('r', []), FakeOutput('f', []), path=path, armed=lambda: False).thermostat_on()
        self.armed = True
        saddle = heater.SaddleHeater(self.relay, self.fet, clock=self.clock, path=path, armed=lambda: self.armed)
        with self.assertLogs('pi_tracker.heater', 'INFO') as logs:
            saddle.restore()
        self.assertEqual(self.calls, [])
        self.assertIn('from before the restart, once the alarm is disarmed', logs.output[-1])
        self.armed = False
        saddle.follow_alarm()
        self.assertEqual(self.calls, ['relay on'])

    def test_once_closed_follow_alarm_does_nothing(self):
        self.heater.thermostat_on()
        self.heater.close()
        del self.calls[:]
        self.arm()
        self.arm(False)
        self.assertEqual(self.calls, [])

    def test_by_default_it_follows_the_alarm_module(self):
        self.addCleanup(setattr, alarm, 'current', alarm.current)
        alarm.current = alarm.AlarmState()
        saddle = heater.SaddleHeater(self.relay, self.fet)
        alarm.current.arm()
        saddle.follow_alarm()
        self.assertEqual(saddle.state()['paused'], 1)


class SavedStateTest(unittest.TestCase):
    """heater_on in heater.json, across a restart."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = os.path.join(directory.name, 'state', heater.FILE_NAME)
        self.calls = []

    def start(self):
        """A heater on the file, as after a restart: both off."""
        self.relay, self.fet = FakeOutput('relay', self.calls), FakeOutput('fet', self.calls)
        self.clock = FakeClock()
        return heater.SaddleHeater(self.relay, self.fet, clock=self.clock, path=self.path)

    def saved_on(self):
        """heater.json with heater_on on, as the tracker left it."""
        saddle = self.start()
        saddle.thermostat_on()
        saddle.close()
        del self.calls[:]

    def saved(self):
        with open(self.path) as f:
            return json.load(f)['heater_on']

    def write(self, text):
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        with open(self.path, 'w') as f:
            f.write(text)

    def test_heater_on_is_saved_and_carries_on_after_a_restart(self):
        saddle = self.start()
        saddle.thermostat_on()
        self.assertIs(self.saved(), True)
        saddle.close()
        self.assertIs(self.saved(), True)  # stopping isn't heater_off
        saddle = self.start()
        self.assertEqual(saddle.state(), {'relay': 0, 'fet': 0, 'thermostat': 0, 'paused': 0})
        with self.assertLogs('pi_tracker.heater', 'INFO') as logs:
            saddle.restore()
        self.assertEqual(saddle.state(), {'relay': 1, 'fet': 0, 'thermostat': 1, 'paused': 0})
        self.assertIn('heater_on carries on from before the restart', logs.output[-1])

    def test_a_heater_off_during_start_up_wins_over_the_saved_heater_on(self):
        # The broker keeps QoS 1 commands sent while the tracker was down, and hands them over on connecting
        self.saved_on()
        saddle = self.start()
        saddle.thermostat_off()
        self.assertIs(self.saved(), False)
        saddle.restore()
        self.assertEqual(saddle.state(), {'relay': 0, 'fet': 0, 'thermostat': 0, 'paused': 0})

    def test_a_command_by_hand_during_start_up_ends_the_saved_heater_on_too(self):
        self.saved_on()
        saddle = self.start()
        saddle.switch_relay(False)
        self.assertIs(self.saved(), False)
        saddle.restore()
        self.assertEqual(saddle.state(), {'relay': 0, 'fet': 0, 'thermostat': 0, 'paused': 0})

    def test_heater_on_during_start_up_leaves_restore_nothing_to_do(self):
        self.saved_on()
        saddle = self.start()
        saddle.thermostat_on()
        with self.assertNoLogs('pi_tracker.heater', 'INFO'):
            saddle.restore()
        self.assertEqual(saddle.state(), {'relay': 1, 'fet': 0, 'thermostat': 1, 'paused': 0})

    def test_once_closed_restore_does_nothing(self):
        self.saved_on()
        saddle = self.start()
        saddle.close()
        del self.calls[:]
        saddle.restore()
        self.assertEqual(self.calls, [])

    def test_restore_doesnt_write_heater_json_again(self):
        self.saved_on()
        saddle = self.start()
        with mock.patch('pi_tracker.heater.write_atomically') as write:
            saddle.restore()
        write.assert_not_called()
        self.assertEqual(saddle.state()['thermostat'], 1)

    def test_after_a_restore_missing_readings_are_reported_after_stale_s(self):
        self.saved_on()
        saddle = self.start()
        saddle.restore()
        self.assertIsNone(saddle.tick())  # the sensor loop hasn't started yet
        self.clock.now += heater.STALE_S + 1
        with self.assertLogs('pi_tracker.heater', 'WARNING'):
            self.assertIn('no thermistor readings', saddle.tick())

    def test_heater_off_is_saved(self):
        saddle = self.start()
        saddle.thermostat_on()
        saddle.thermostat_off()
        self.assertIs(self.saved(), False)
        saddle = self.start()
        saddle.restore()
        self.assertEqual(saddle.state(), {'relay': 0, 'fet': 0, 'thermostat': 0, 'paused': 0})

    def test_a_cut_off_saves_it_as_off(self):
        saddle = self.start()
        saddle.thermostat_on()
        saddle.update_readings({'AIN3': 60.0})
        with self.assertLogs('pi_tracker.heater', 'WARNING'):
            saddle.tick()
        self.assertIs(self.saved(), False)

    def test_switching_by_hand_ends_it_and_isnt_saved(self):
        saddle = self.start()
        saddle.thermostat_on()
        saddle.switch_relay(True)
        self.assertIs(self.saved(), False)
        saddle = self.start()
        saddle.restore()
        self.assertEqual(saddle.state(), {'relay': 0, 'fet': 0, 'thermostat': 0, 'paused': 0})

    def test_restored_while_the_bike_battery_is_off_it_waits(self):
        self.start().thermostat_on()
        saddle = self.start()
        saddle.pause()  # the first bike battery reading said off
        del self.calls[:]
        with self.assertLogs('pi_tracker.heater', 'INFO') as logs:
            saddle.restore()
        self.assertEqual(self.calls, [])
        self.assertIn('once the bike battery is back', logs.output[-1])
        saddle.resume()
        self.assertEqual(self.calls, ['relay on'])

    def test_only_a_change_is_written(self):
        saddle = self.start()
        saddle.thermostat_on()
        with mock.patch('pi_tracker.heater.write_atomically') as write:
            saddle.thermostat_on()  # already on
            saddle.pause()
            saddle.resume()
            saddle.close()
        write.assert_not_called()

    def test_without_the_file_it_stays_off(self):
        self.start().restore()
        self.assertEqual(self.calls, [])

    def test_an_unreadable_file_leaves_it_off(self):
        self.write('{"heater_on": tr')
        with self.assertLogs('pi_tracker.heater', 'ERROR') as logs:
            saddle = self.start()
        saddle.restore()
        self.assertEqual(self.calls, [])
        self.assertIn("Can't read the saved heater state", logs.output[0])

    def test_an_unknown_value_leaves_it_off(self):
        self.write('{"heater_on": 1}\n')
        with self.assertLogs('pi_tracker.heater', 'ERROR') as logs:
            saddle = self.start()
        saddle.restore()
        self.assertEqual(self.calls, [])
        self.assertIn('Unknown heater state 1', logs.output[0])

    def test_a_failed_save_is_logged_and_the_heater_still_works(self):
        saddle = self.start()
        with mock.patch('pi_tracker.heater.write_atomically', side_effect=OSError(30, 'Read-only file system')):
            with self.assertLogs('pi_tracker.heater', 'ERROR') as logs:
                saddle.thermostat_on()
        self.assertEqual(saddle.state(), {'relay': 1, 'fet': 0, 'thermostat': 1, 'paused': 0})
        self.assertIn("Can't save the heater state", logs.output[0])

    def test_without_a_path_nothing_is_saved_or_restored(self):
        saddle = heater.SaddleHeater(FakeOutput('relay', self.calls), FakeOutput('fet', self.calls))
        with mock.patch('pi_tracker.heater.write_atomically') as write:
            saddle.thermostat_on()
            saddle.thermostat_off()
            saddle.restore()
        write.assert_not_called()
        self.assertEqual(self.calls, ['relay on', 'fet off', 'relay off'])


@unittest.skipUnless(HAVE_GPIOZERO, 'gpiozero is not installed')
class PinsTest(unittest.TestCase):
    def setUp(self):
        from gpiozero.pins.mock import MockFactory
        self.factory = MockFactory()
        self.relay_pin = self.factory.pin(heater.RELAY_PIN)
        self.fet_pin = self.factory.pin(heater.FET_PIN)

    def test_both_start_off_and_each_is_on_while_its_pin_is_high(self):
        saddle = heater.SaddleHeater.open(pin_factory=self.factory)
        self.assertEqual((self.relay_pin.function, self.fet_pin.function), ('output', 'output'))
        self.assertEqual((self.relay_pin.state, self.fet_pin.state), (0, 0))
        self.assertEqual(saddle.state(), {'relay': 0, 'fet': 0, 'thermostat': 0, 'paused': 0})

        saddle.switch_relay(True)
        saddle.switch_fet(True)
        self.assertEqual((self.relay_pin.state, self.fet_pin.state), (1, 1))
        self.assertEqual(saddle.state(), {'relay': 1, 'fet': 1, 'thermostat': 0, 'paused': 0})
        saddle.close()

    def test_closed_it_drives_nothing_and_takes_no_commands(self):
        from gpiozero import GPIODeviceClosed
        saddle = heater.SaddleHeater.open(pin_factory=self.factory)
        saddle.switch_relay(True)
        saddle.switch_fet(True)
        saddle.close()
        self.assertEqual((self.relay_pin.state, self.fet_pin.state), (0, 0))  # the last levels: off
        self.assertEqual((self.relay_pin.function, self.fet_pin.function), ('input', 'input'))
        with self.assertRaises(GPIODeviceClosed):
            saddle.switch_fet(True)

    def test_the_thermostat_settings_are_passed_on(self):
        saddle = heater.SaddleHeater.open(pin_factory=self.factory, setpoint_c=40.0, hysteresis_c=2.0, cutoff_c=50.0)
        saddle.thermostat_on()
        saddle.update_readings({'AIN3': 38.0})
        saddle.tick()
        self.assertEqual((self.relay_pin.state, self.fet_pin.state), (1, 1))  # 2 °C under 40: on
        saddle.update_readings({'AIN3': 40.0})
        saddle.tick()
        self.assertEqual((self.relay_pin.state, self.fet_pin.state), (1, 0))
        saddle.close()

    def test_the_path_is_passed_on(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, heater.FILE_NAME)
            saddle = heater.SaddleHeater.open(pin_factory=self.factory, path=path)
            saddle.thermostat_on()
            saddle.close()
            with open(path) as f:
                self.assertIs(json.load(f)['heater_on'], True)

    def test_when_the_fet_pin_is_taken_the_relay_pin_is_let_go(self):
        from gpiozero import DigitalOutputDevice, GPIOPinInUse
        taken = DigitalOutputDevice(heater.FET_PIN, pin_factory=self.factory)
        with self.assertRaises(GPIOPinInUse):
            heater.SaddleHeater.open(pin_factory=self.factory)
        DigitalOutputDevice(heater.RELAY_PIN, pin_factory=self.factory).close()  # free again
        taken.close()


if __name__ == '__main__':
    unittest.main()

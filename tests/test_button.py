import importlib.util
import unittest

from pi_tracker import actions, alarm, button, heater

HAVE_GI = importlib.util.find_spec('gi') is not None


def events(sw1):
    return {'data': {'SW1': sw1, 'SW2': 'NO_EVENT', 'SW3': 'NO_EVENT'}, 'error': 'NO_ERROR'}


BUS_ERROR = {'error': 'COMMUNICATION_ERROR'}


class FakeStatus:
    """The PiJuice status calls the button uses, each added to `calls`. GetButtonEvents answers with the next of
    `replies`, then NO_EVENT."""

    def __init__(self, replies):
        self.replies = list(replies)
        self.calls = []
        self.status_reply = {'data': {}, 'error': 'NO_ERROR'}

    def GetButtonEvents(self):
        self.calls.append('GetButtonEvents')
        return self.replies.pop(0) if self.replies else events('NO_EVENT')

    def GetStatus(self):
        self.calls.append('GetStatus')
        return self.status_reply

    def AcceptButtonEvent(self, name):
        self.calls.append('AcceptButtonEvent ' + name)


class FakePiJuice:
    def __init__(self, *replies):
        self.status = FakeStatus(replies)


class ButtonTestCase(unittest.TestCase):
    def setUp(self):
        self.saved = alarm.current, heater.current, button.current, button._drop_asked
        alarm.current = alarm.AlarmState()
        heater.current = None
        button.current = None
        button._drop_asked = False
        self.now = 1000.0
        self.scheduled = []  # what the button handed to the main loop

    def tearDown(self):
        alarm.current, heater.current, button.current, button._drop_asked = self.saved

    def start(self, *replies, poll_s=2):
        """button.current, over a PiJuice whose SW1 answers `replies`."""
        self.pijuice = FakePiJuice(*replies)
        button.current = button.Button(self.pijuice, poll_s, clock=lambda: self.now, schedule=self.scheduled.append)
        return button.current

    def calls(self):
        """The PiJuice calls since the last time."""
        calls = list(self.pijuice.status.calls)
        del self.pijuice.status.calls[:]
        return calls


class DisarmedTest(ButtonTestCase):
    def test_single_press_arms_and_is_accepted(self):
        self.assertTrue(self.start(events('SINGLE_PRESS')).check_button())
        self.assertEqual(alarm.current.state, alarm.ARMED)
        self.assertEqual(self.calls(), ['GetButtonEvents', 'AcceptButtonEvent SW1'])

    def test_no_event_does_nothing(self):
        self.assertTrue(self.start().check_button())
        self.assertEqual(alarm.current.state, alarm.DISARMED)
        self.assertEqual(self.calls(), ['GetButtonEvents'])

    def test_long_press_is_left_for_the_pijuice_software(self):
        self.start(events('LONG_PRESS1')).check_button()
        self.assertEqual(alarm.current.state, alarm.DISARMED)
        self.assertEqual(self.calls(), ['GetButtonEvents'])

    def test_an_error_is_read_once_per_poll_and_logged_once(self):
        sw1 = self.start(BUS_ERROR, BUS_ERROR, BUS_ERROR)
        with self.assertLogs('pi_tracker.button', 'WARNING') as logs:
            for _ in range(3):
                self.assertTrue(sw1.check_button())
        self.assertEqual(len(logs.output), 1)
        self.assertEqual(self.calls(), ['GetButtonEvents'] * 3)

    def test_recovery_after_an_error_is_logged(self):
        sw1 = self.start(BUS_ERROR)
        with self.assertLogs('pi_tracker.button', 'INFO') as logs:
            sw1.check_button()
            sw1.check_button()
        self.assertIn('read again', logs.output[-1])


class ArmedTest(ButtonTestCase):
    def setUp(self):
        super().setUp()
        alarm.current.arm()

    def test_sw1_isnt_read(self):
        sw1 = self.start(events('SINGLE_PRESS'))
        sw1.used()
        self.assertTrue(sw1.check_button())
        self.assertEqual(self.calls(), [])
        self.assertEqual(alarm.current.state, alarm.ARMED)

    def test_the_pijuice_is_read_before_it_could_go_quiet_for_over_quiet_max_s(self):
        sw1 = self.start()
        sw1.check_button()  # nothing has read it yet
        self.assertEqual(self.calls(), ['GetStatus'])
        self.now += button.QUIET_MAX_S - 2  # the next poll, 2 s on, would still be in time
        sw1.check_button()
        self.assertEqual(self.calls(), [])
        self.now += 0.5
        sw1.check_button()
        self.assertEqual(self.calls(), ['GetStatus'])

    def test_a_read_by_telemetry_counts(self):
        sw1 = self.start()
        sw1.check_button()
        self.calls()
        self.now += 5
        button.pijuice_used()
        self.now += 7.5
        sw1.check_button()
        self.assertEqual(self.calls(), [])

    def test_a_read_that_failed_doesnt_count(self):
        sw1 = self.start()
        self.pijuice.status.status_reply = BUS_ERROR
        with self.assertLogs('pi_tracker.button', 'WARNING'):
            sw1.check_button()
        sw1.check_button()  # tried again at the next poll
        self.assertEqual(self.calls(), ['GetStatus', 'GetStatus'])

    def test_a_poll_interval_over_quiet_max_s_is_warned_about(self):
        with self.assertLogs('pi_tracker.button', 'WARNING'):
            self.start(poll_s=button.QUIET_MAX_S + 1)
        with self.assertNoLogs('pi_tracker.button', 'WARNING'):
            self.start(poll_s=button.QUIET_MAX_S)


class DropTest(ButtonTestCase):
    """A disarm drops a press made while armed, so it can't arm the alarm again."""

    def setUp(self):
        super().setUp()
        alarm.current.arm()

    def test_the_disarm_hands_the_drop_to_the_main_loop(self):
        sw1 = self.start(events('SINGLE_PRESS'))
        actions.disarm_alarm()
        self.assertEqual(alarm.current.state, alarm.DISARMED)
        self.assertEqual(self.scheduled, [sw1.drop_now])
        with self.assertLogs('pi_tracker.button', 'INFO') as logs:
            self.assertFalse(self.scheduled[0]())  # False: GLib runs it once
        self.assertIn('dropped', logs.output[-1])
        self.assertEqual(self.calls(), ['GetButtonEvents', 'AcceptButtonEvent SW1'])
        sw1.check_button()
        self.assertEqual(alarm.current.state, alarm.DISARMED)
        self.assertEqual(self.calls(), ['GetButtonEvents'])

    def test_a_poll_before_the_main_loop_gets_to_it_drops_it_first(self):
        sw1 = self.start(events('SINGLE_PRESS'))
        actions.disarm_alarm()
        sw1.check_button()
        self.assertEqual(alarm.current.state, alarm.DISARMED)
        self.assertEqual(self.calls(), ['GetButtonEvents', 'AcceptButtonEvent SW1', 'GetButtonEvents'])
        self.scheduled[0]()
        self.assertEqual(self.calls(), [])  # nothing left to drop

    def test_a_disarm_before_the_button_runs_is_dropped_by_its_first_poll(self):
        # The broker hands over a disarm sent while the tracker was down; it can come before main.py makes the button
        actions.disarm_alarm()
        sw1 = self.start(events('SINGLE_PRESS'))
        sw1.check_button()
        self.assertEqual(alarm.current.state, alarm.DISARMED)
        self.assertEqual(self.calls(), ['GetButtonEvents', 'AcceptButtonEvent SW1', 'GetButtonEvents'])

    def test_a_poll_that_still_saw_the_alarm_armed_drops_it_and_reads_no_more(self):
        # The disarm asks for the drop before it changes the alarm
        sw1 = self.start(events('SINGLE_PRESS'))
        button.drop_press()
        sw1.check_button()
        self.assertEqual(self.calls(), ['GetButtonEvents', 'AcceptButtonEvent SW1'])
        self.assertEqual(alarm.current.state, alarm.ARMED)

    def test_if_sw1_cant_be_read_the_drop_waits_and_nothing_arms(self):
        sw1 = self.start(BUS_ERROR, BUS_ERROR, events('SINGLE_PRESS'))
        actions.disarm_alarm()
        with self.assertLogs('pi_tracker.button', 'WARNING'):
            self.scheduled[0]()
            sw1.check_button()
        self.assertEqual(self.calls(), ['GetButtonEvents', 'GetButtonEvents'])  # no poll after a failed drop
        sw1.check_button()
        self.assertEqual(alarm.current.state, alarm.DISARMED)
        self.assertEqual(self.calls(), ['GetButtonEvents', 'AcceptButtonEvent SW1', 'GetButtonEvents'])

    def test_a_failure_on_the_main_loop_is_logged_and_left_to_the_next_poll(self):
        self.start()
        actions.disarm_alarm()

        def broken():
            raise OSError(121, 'Remote I/O error')
        self.pijuice.status.GetButtonEvents = broken
        with self.assertLogs('pi_tracker.button', 'ERROR'):
            self.assertFalse(self.scheduled[0]())
        self.assertTrue(button._drop_asked)

    def test_other_sw1_events_are_left_alone(self):
        self.start(events('LONG_PRESS1'))
        actions.disarm_alarm()
        self.scheduled[0]()
        self.assertEqual(self.calls(), ['GetButtonEvents'])

    def test_a_disarm_while_disarmed_drops_nothing(self):
        alarm.current.disarm()
        self.start(events('SINGLE_PRESS'))
        actions.disarm_alarm()
        self.assertEqual(self.scheduled, [])
        self.assertFalse(button._drop_asked)

    @unittest.skipUnless(HAVE_GI, 'PyGObject is not installed')
    def test_by_default_the_drop_runs_on_the_glib_main_loop(self):
        from gi.repository import GLib
        pijuice = FakePiJuice(events('SINGLE_PRESS'))
        button.current = button.Button(pijuice, 2)
        actions.disarm_alarm()
        context = GLib.MainContext.default()
        for _ in range(100):  # anything other tests left there runs too
            if pijuice.status.calls or not context.pending():
                break
            context.iteration(False)
        self.assertEqual(pijuice.status.calls, ['GetButtonEvents', 'AcceptButtonEvent SW1'])


if __name__ == '__main__':
    unittest.main()

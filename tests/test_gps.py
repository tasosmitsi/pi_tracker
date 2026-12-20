import datetime
import json
import types
import unittest
from unittest import mock

from pi_tracker import history
from pi_tracker.tracking import gps
from tests.test_nmea import FIX

THREEGPP, RAW, NMEA = 1, gps.GPS_RAW, gps.GPS_NMEA


class FakeFlags(int):
    """Stands in for ModemManager's location source flags, the type setup() wants."""


class FakeNmea:
    def __init__(self, traces):
        self.traces = traces

    def get_traces(self):
        return self.traces


class FakeCell:
    def get_operator_code(self):
        return '20404'

    def get_location_area_code(self):
        return 0

    def get_tracking_area_code(self):
        return 1234

    def get_cell_id(self):
        return 5678901


class FakeLocation:
    """The modem's location interface. Its calls answer when answer() runs, as GLib's do from the main loop."""

    def __init__(self, enabled=THREEGPP, traces=FIX, cell=None, fail=None):
        self.enabled = FakeFlags(enabled)
        self.traces = traces
        self.cell = cell
        self.fail = fail      # what setup_finish raises
        self.setups = []      # the sources asked for
        self.reads = 0
        self.waiting = []

    def get_enabled(self):
        return self.enabled

    def signals_location(self):
        return False

    def setup(self, sources, signals, cancellable, callback):
        assert isinstance(sources, FakeFlags) and signals is False
        self.setups.append(int(sources))
        self.waiting.append(lambda: callback(self, sources))

    def setup_finish(self, sources):
        if self.fail:
            raise RuntimeError(self.fail)
        self.enabled = FakeFlags(sources)
        return True

    def get_full(self, cancellable, callback):
        self.reads += 1
        self.waiting.append(lambda: callback(self, 'result'))

    def get_full_finish(self, result):
        return True, self.cell, None if self.traces is None else FakeNmea(self.traces), None, None

    def answer(self):
        waiting, self.waiting = self.waiting, []
        for call in waiting:
            call()


class GpsTest(unittest.TestCase):
    def setUp(self):
        self.published = []
        self.clock = [100.0]
        self.now = datetime.datetime(1994, 3, 23, 12, 35, 21, 500000, tzinfo=datetime.timezone.utc)
        self.watcher = types.SimpleNamespace(location=FakeLocation())
        record = mock.patch.object(history, 'record')
        self.record = record.start()
        self.addCleanup(record.stop)

    def gps(self, on=True):
        return gps.Gps(lambda topic, message: self.published.append((topic, message)), self.watcher, on=on,
                       clock=lambda: self.clock[0], now=lambda: self.now)

    def round(self, tracker):
        self.assertTrue(tracker.tick())
        self.watcher.location.answer()

    def messages(self):
        return [json.loads(message) for topic, message in self.published if topic == 'telemetry/gps']

    def test_it_switches_the_gnss_on_and_keeps_the_other_sources(self):
        with self.assertLogs('pi_tracker.tracking.gps', 'INFO') as logs:
            self.round(self.gps())
        self.assertEqual(self.watcher.location.setups, [THREEGPP | NMEA])
        self.assertEqual(self.watcher.location.enabled, THREEGPP | NMEA)
        self.assertIn('GNSS switched on', logs.output[0])
        self.assertEqual(self.published, [])

    def test_once_on_every_round_goes_out(self):
        self.watcher.location = FakeLocation(enabled=THREEGPP | NMEA, cell=FakeCell())
        tracker = self.gps()
        self.round(tracker)
        self.round(tracker)
        self.assertEqual(self.watcher.location.setups, [])
        first, second = self.messages()
        self.assertEqual(first, second)
        self.assertEqual(first['fix'], True)
        self.assertEqual(first['time'], '1994-03-23T12:35:19Z')
        self.assertEqual(first['age_s'], 2.5)
        self.assertEqual((first['latitude'], first['longitude'], first['satellites_used']), (48.1173, 11.516667, 8))
        self.assertIsNone(first['on_s'])  # it was on already
        self.assertEqual(first['cell'], {'operator': '20404', 'lac': 0, 'tac': 1234, 'cell_id': 5678901})
        self.assertEqual(first['in_view']['glonass'], [[79, 55, 313, 38]])

    def test_the_message_has_the_fields_then_cell_and_in_view(self):
        message = self.gps().message(FIX)
        self.assertEqual(list(message), list(gps.FIELDS) + ['cell', 'in_view'])

    def test_the_history_gets_the_fields(self):
        self.watcher.location = FakeLocation(enabled=THREEGPP | NMEA)
        self.round(self.gps())
        values = self.record.call_args.args[0]
        self.assertEqual(list(values), ['gps.' + key for key in gps.FIELDS])
        self.assertEqual((values['gps.latitude'], values['gps.hdop']), (48.1173, 0.9))

    def test_on_s_counts_from_switching_on_and_the_first_fix_is_logged_once(self):
        tracker = self.gps()
        self.round(tracker)  # switched on at 100
        self.clock[0] = 147.4
        with self.assertLogs('pi_tracker.tracking.gps', 'INFO') as logs:
            self.round(tracker)
            self.round(tracker)
        self.assertEqual([message['on_s'] for message in self.messages()], [47, 47])
        self.assertEqual(len([line for line in logs.output if 'first fix' in line]), 1)
        self.assertIn('first fix 47 s after switching on, from 8 satellites, HDOP 0.9', logs.output[0])

    def test_without_a_modem_nothing_happens(self):
        self.watcher.location = None
        self.assertTrue(self.gps().tick())
        self.assertEqual(self.published, [])

    def test_wanted_off_it_leaves_the_gnss_alone_but_reads_it_if_switched_on_by_hand(self):
        tracker = self.gps(on=False)
        self.round(tracker)
        self.assertEqual((self.watcher.location.setups, self.watcher.location.reads), ([], 0))
        self.watcher.location.enabled = FakeFlags(THREEGPP | NMEA)
        self.round(tracker)
        self.assertEqual(len(self.messages()), 1)

    def test_one_call_at_a_time(self):
        self.watcher.location = FakeLocation(enabled=THREEGPP | NMEA)
        tracker = self.gps()
        tracker.tick()
        tracker.tick()
        self.assertEqual(self.watcher.location.reads, 1)
        self.watcher.location.answer()
        tracker.tick()
        self.assertEqual(self.watcher.location.reads, 2)

    def test_gps_off_switches_raw_and_nmea_off_and_it_stays_off(self):
        self.watcher.location = FakeLocation(enabled=THREEGPP | RAW | NMEA)
        tracker = self.gps()
        with self.assertLogs('pi_tracker.tracking.gps', 'INFO') as logs:
            self.assertTrue(tracker.switch(False))
            self.watcher.location.answer()
        self.assertEqual(self.watcher.location.setups, [THREEGPP])
        self.assertIn('GNSS switched off', logs.output[0])
        self.round(tracker)
        self.assertEqual((self.watcher.location.setups, self.watcher.location.reads), ([THREEGPP], 0))

    def test_after_gps_off_on_s_is_unknown_again(self):
        tracker = self.gps()
        self.round(tracker)  # switched on
        tracker.switch(False)
        self.watcher.location.answer()
        self.watcher.location.enabled = FakeFlags(THREEGPP | NMEA)  # by hand, with mmcli
        self.round(tracker)
        self.assertIsNone(self.messages()[0]['on_s'])

    def test_gps_on_switches_it_on_at_once(self):
        tracker = self.gps(on=False)
        self.assertTrue(tracker.switch(True))
        self.assertEqual(self.watcher.location.setups, [THREEGPP | NMEA])

    def test_gps_on_without_a_modem_says_so(self):
        self.watcher.location = None
        tracker = self.gps(on=False)
        self.assertFalse(tracker.switch(True))
        self.assertTrue(tracker.on)

    def test_a_failure_goes_out_on_errors_once(self):
        self.watcher.location = FakeLocation(fail='not authorized')
        tracker = self.gps()
        with self.assertLogs('pi_tracker.tracking.gps', 'ERROR'):
            self.round(tracker)
            self.round(tracker)
        self.assertEqual(self.published, [('errors', 'GPS: switching the GNSS on failed: not authorized')])
        self.assertEqual(len(self.watcher.location.setups), 2)  # it keeps trying

    def test_after_a_command_the_same_failure_goes_out_again(self):
        self.watcher.location = FakeLocation(fail='not authorized')
        tracker = self.gps()
        with self.assertLogs('pi_tracker.tracking.gps', 'ERROR'):
            self.round(tracker)
            tracker.switch(True)
            self.watcher.location.answer()
        self.assertEqual([topic for topic, message in self.published], ['errors', 'errors'])

    def test_nothing_from_the_gnss_yet_nothing_goes_out(self):
        self.watcher.location = FakeLocation(enabled=THREEGPP | NMEA, traces=[])
        self.round(self.gps())
        self.watcher.location.traces = None
        self.round(self.gps())
        self.assertEqual(self.published, [])


if __name__ == '__main__':
    unittest.main()

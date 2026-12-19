import datetime
import json
import os
import tempfile
import types
import unittest
from unittest import mock

from pi_tracker import history, settings

START = datetime.datetime(2026, 12, 8, 10, 0, tzinfo=datetime.timezone.utc)
UTC = datetime.timezone.utc
FIELD = 'power_management.battery_current'


class FakeClient:
    """Like paho's client: publish() answers with an rc, 0 when it took the message."""

    def __init__(self, rc=0, error=None, refuse_after=None):
        self.published = []
        self.rc = rc
        self.error = error
        self.refuse_after = refuse_after  # takes this many messages, then answers 4 (paho's MQTT_ERR_NO_CONN)

    def publish(self, topic, payload, qos=0, retain=False):
        if self.error:
            raise self.error
        rc = 4 if self.refuse_after is not None and len(self.published) >= self.refuse_after else self.rc
        if rc == 0:
            self.published.append((topic, json.loads(payload), qos, retain))
        return types.SimpleNamespace(rc=rc)


class HistoryTestCase(unittest.TestCase):
    def setUp(self):
        self.saved = settings.current
        settings.current = settings.Settings(mqtt=settings.MqttSettings(client_id='bike1', qos=1, retain=False))
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = tmp.name
        self.folder = os.path.join(tmp.name, 'history')
        self.rounds = 0
        self.mono = 0.0

    def tearDown(self):
        settings.current = self.saved

    def now(self):
        """A telemetry round every 50 s, a little past the second."""
        self.rounds += 1
        return START + datetime.timedelta(seconds=50 * self.rounds, microseconds=250000)

    def keeper(self, fields=(FIELD,), send=True, save=False, max_readings=2000, settled=True):
        """A History; settled: past its start-up grace."""
        keeper = history.History(fields, send=send, directory=self.folder if save else None,
                                 max_readings=max_readings, now=self.now, clock=lambda: self.mono)
        if settled:
            self.mono += history.STARTUP_GRACE_S
        return keeper

    def record(self, keeper, *currents):
        for current in currents:
            keeper.record({FIELD: current})

    def files(self):
        return sorted(os.listdir(self.folder)) if os.path.isdir(self.folder) else []

    def lines(self, name):
        with open(os.path.join(self.folder, name)) as f:
            return [json.loads(line) for line in f]

    def write(self, name, *readings, tail=''):
        os.makedirs(self.folder, exist_ok=True)
        with open(os.path.join(self.folder, name), 'w') as f:
            f.write(''.join(json.dumps(reading) + '\n' for reading in readings) + tail)

    @staticmethod
    def reading(time, current):
        return {'time': time, FIELD: current}


class SendTest(HistoryTestCase):
    def test_an_outage_goes_out_once_back_in_one_retained_message(self):
        keeper = self.keeper()
        with self.assertLogs('pi_tracker.history', 'INFO') as logs:
            self.record(keeper, 410, 420)
        self.assertIn(f'Offline: keeping {FIELD} each telemetry round, to send once back online', logs.output[0])
        client = FakeClient()
        with self.assertLogs('pi_tracker.history', 'INFO') as logs:
            keeper.back_online(client)
            keeper.back_online(client)
        self.assertEqual(client.published, [('bike1/history', {
            'start': '2026-12-08T10:00:50+00:00', 'end': '2026-12-08T10:01:40+00:00',
            'readings': [self.reading('2026-12-08T10:00:50+00:00', 410), self.reading('2026-12-08T10:01:40+00:00', 420)],
        }, 1, True)])
        self.assertIn('Sent 2 readings kept while offline on history', logs.output[0])

    def test_each_outage_sends_only_its_own_readings(self):
        keeper = self.keeper()
        self.record(keeper, 410)
        keeper.back_online(FakeClient())
        self.record(keeper, 420)
        client = FakeClient()
        keeper.back_online(client)
        self.assertEqual([r[FIELD] for r in client.published[0][1]['readings']], [420])

    def test_back_online_without_an_outage_sends_nothing(self):
        client = FakeClient()
        self.keeper().back_online(client)
        self.assertEqual(client.published, [])

    def test_a_refused_message_is_kept_for_the_next_round(self):
        keeper = self.keeper()
        self.record(keeper, 410, 420)
        with self.assertLogs('pi_tracker.history', 'WARNING') as logs:
            keeper.back_online(FakeClient(rc=4))
        self.assertIn('Publishing the 2 readings kept while offline failed (4); the next round tries again',
                      logs.output[0])
        self.record(keeper, 430)
        client = FakeClient()
        keeper.back_online(client)
        self.assertEqual([r[FIELD] for r in client.published[0][1]['readings']], [410, 420, 430])

    def test_a_publish_that_raises_keeps_everything(self):
        keeper = self.keeper()
        self.record(keeper, 410)
        with self.assertLogs('pi_tracker.history', 'WARNING') as logs:
            keeper.back_online(FakeClient(error=ValueError('bad topic')))
        self.assertIn('bad topic', logs.output[0])
        client = FakeClient()
        keeper.back_online(client)
        self.assertEqual(len(client.published[0][1]['readings']), 1)

    def test_when_full_the_oldest_go_with_one_warning(self):
        keeper = self.keeper(max_readings=3)
        with self.assertLogs('pi_tracker.history', 'INFO') as logs:
            self.record(keeper, 1, 2, 3, 4, 5)
        warnings = [line for line in logs.output if line.startswith('WARNING')]
        self.assertEqual(warnings, ['WARNING:pi_tracker.history:3 readings kept for sending while offline: '
                                    'from now on the oldest go'])
        client = FakeClient()
        keeper.back_online(client)
        sent = client.published[0][1]
        self.assertEqual([r[FIELD] for r in sent['readings']], [3, 4, 5])
        # start and end are the outage's: it started before the first reading sent
        self.assertEqual((sent['start'], sent['readings'][0]['time'], sent['end']),
                         ('2026-12-08T10:00:50+00:00', '2026-12-08T10:02:30+00:00', '2026-12-08T10:04:10+00:00'))

    def test_after_sending_a_full_outage_the_next_one_warns_again(self):
        keeper = self.keeper(max_readings=2)
        for _ in range(2):
            with self.assertLogs('pi_tracker.history', 'WARNING'):
                self.record(keeper, 1, 2, 3)
            keeper.back_online(FakeClient())

    def test_times_are_utc_by_default(self):
        keeper = history.History([FIELD])
        keeper.back_online(FakeClient())  # connected once: no start-up grace
        keeper.record({FIELD: 410})
        client = FakeClient()
        keeper.back_online(client)
        time = datetime.datetime.fromisoformat(client.published[0][1]['readings'][0]['time'])
        self.assertEqual(time.utcoffset(), datetime.timedelta(0))
        self.assertLess(abs(datetime.datetime.now(UTC) - time), datetime.timedelta(seconds=5))


class StartupGraceTest(HistoryTestCase):
    def test_right_after_a_start_offline_is_not_an_outage_yet(self):
        keeper = self.keeper(settled=False)
        self.mono = history.STARTUP_GRACE_S - 1
        self.record(keeper, 410)
        client = FakeClient()
        keeper.back_online(client)
        self.assertEqual(client.published, [])

    def test_after_the_grace_it_is(self):
        keeper = self.keeper(settled=False)
        self.mono = history.STARTUP_GRACE_S
        self.record(keeper, 410)
        client = FakeClient()
        keeper.back_online(client)
        self.assertEqual(len(client.published), 1)

    def test_once_connected_offline_is_an_outage_at_once(self):
        keeper = self.keeper(settled=False)
        keeper.back_online(FakeClient())
        self.record(keeper, 410)
        client = FakeClient()
        keeper.back_online(client)
        self.assertEqual(len(client.published), 1)


class SaveTest(HistoryTestCase):
    def test_each_reading_goes_to_the_outage_file_as_it_goes(self):
        keeper = self.keeper(send=False, save=True)
        with self.assertLogs('pi_tracker.history', 'INFO') as logs:
            self.record(keeper, 410, 420)
        part = '2026-12-08T10-00-50Z.jsonl.part'
        self.assertIn(f'each telemetry round, in {os.path.join(self.folder, part)}', logs.output[0])
        self.assertEqual(self.files(), [part])
        self.assertEqual(self.lines(part), [self.reading('2026-12-08T10:00:50+00:00', 410),
                                            self.reading('2026-12-08T10:01:40+00:00', 420)])

    def test_back_online_the_file_is_named_after_its_first_and_last_reading_and_nothing_is_sent(self):
        keeper = self.keeper(send=False, save=True)
        self.record(keeper, 410, 420)
        client = FakeClient()
        with self.assertLogs('pi_tracker.history', 'INFO') as logs:
            keeper.back_online(client)
        name = '2026-12-08T10-00-50Z_2026-12-08T10-01-40Z.jsonl'
        self.assertEqual(self.files(), [name])
        self.assertEqual(len(self.lines(name)), 2)
        self.assertEqual(client.published, [])
        self.assertIn('Saved the outage in ' + os.path.join(self.folder, name), logs.output[0])

    def test_each_outage_gets_a_file_of_its_own(self):
        keeper = self.keeper(send=False, save=True)
        self.record(keeper, 410)
        keeper.back_online(FakeClient())
        self.record(keeper, 420, 430)
        keeper.back_online(FakeClient())
        self.assertEqual(self.files(), ['2026-12-08T10-00-50Z_2026-12-08T10-00-50Z.jsonl',
                                        '2026-12-08T10-01-40Z_2026-12-08T10-02-30Z.jsonl'])

    def test_with_both_it_is_sent_and_saved(self):
        keeper = self.keeper(save=True)
        with self.assertLogs('pi_tracker.history', 'INFO') as logs:
            self.record(keeper, 410)
        self.assertIn('to send once back online and in ', logs.output[0])
        client = FakeClient()
        keeper.back_online(client)
        self.assertEqual(len(client.published), 1)
        self.assertEqual(self.files(), ['2026-12-08T10-00-50Z_2026-12-08T10-00-50Z.jsonl'])

    def test_a_refused_message_leaves_the_file_going_on(self):
        keeper = self.keeper(save=True)
        self.record(keeper, 410)
        with self.assertLogs('pi_tracker.history', 'WARNING'):
            keeper.back_online(FakeClient(rc=4))
        self.assertEqual(self.files(), ['2026-12-08T10-00-50Z.jsonl.part'])
        keeper.back_online(FakeClient())
        self.assertEqual(self.files(), ['2026-12-08T10-00-50Z_2026-12-08T10-00-50Z.jsonl'])

    def test_when_the_file_cant_be_written_it_is_logged_once_and_sending_still_works(self):
        with open(self.folder, 'w'):
            pass  # a file where the folder should be
        keeper = self.keeper(save=True)
        with self.assertLogs('pi_tracker', 'INFO') as logs:
            self.record(keeper, 410, 420, 430)
        self.assertEqual(len([line for line in logs.output if line.startswith('ERROR')]), 1)
        self.assertIn('Saving the history failed', '\n'.join(logs.output))
        client = FakeClient()
        keeper.back_online(client)
        self.assertEqual(len(client.published[0][1]['readings']), 3)

    def test_when_full_the_warning_says_the_file_keeps_them_all(self):
        keeper = self.keeper(save=True, max_readings=1)
        with self.assertLogs('pi_tracker.history', 'WARNING') as logs:
            self.record(keeper, 1, 2)
        self.assertIn('from now on the oldest go (the file keeps them all)', logs.output[0])
        keeper.back_online(FakeClient())
        self.assertEqual(len(self.lines(self.files()[0])), 2)


class ResumeTest(HistoryTestCase):
    def test_after_a_restart_in_an_outage_its_file_carries_on(self):
        self.record(self.keeper(save=True), 410, 420)
        with self.assertLogs('pi_tracker.history', 'INFO') as logs:
            keeper = self.keeper(save=True)
        self.assertIn('The outage from 2026-12-08T10:00:50+00:00 goes on in ', logs.output[0])
        self.record(keeper, 430)
        self.assertEqual(self.files(), ['2026-12-08T10-00-50Z.jsonl.part'])
        client = FakeClient()
        keeper.back_online(client)
        self.assertEqual([r[FIELD] for r in client.published[0][1]['readings']], [410, 420, 430])
        self.assertEqual(self.files(), ['2026-12-08T10-00-50Z_2026-12-08T10-02-30Z.jsonl'])

    def test_it_carries_on_even_within_the_start_up_grace(self):
        self.record(self.keeper(save=True), 410)
        keeper = self.keeper(save=True, settled=False)
        self.record(keeper, 420)
        self.assertEqual(len(self.lines('2026-12-08T10-00-50Z.jsonl.part')), 2)

    def test_back_online_at_once_after_the_restart_it_is_sent_and_renamed(self):
        self.record(self.keeper(save=True), 410, 420)
        keeper = self.keeper(save=True)
        client = FakeClient()
        keeper.back_online(client)
        self.assertEqual(len(client.published[0][1]['readings']), 2)
        self.assertEqual(self.files(), ['2026-12-08T10-00-50Z_2026-12-08T10-01-40Z.jsonl'])

    def test_older_files_still_going_on_are_renamed_at_start(self):
        self.write('2026-12-07T08-00-00Z.jsonl.part', self.reading('2026-12-07T08:00:00+00:00', 1),
                   self.reading('2026-12-07T08:05:00+00:00', 2))
        self.write('2026-12-07T09-00-00Z.jsonl.part')  # empty: ends where it started
        self.write('2026-12-08T09-00-00Z.jsonl.part', self.reading('2026-12-08T09:00:00+00:00', 3))
        self.keeper(save=True)
        self.assertEqual(self.files(), ['2026-12-07T08-00-00Z_2026-12-07T08-05-00Z.jsonl',
                                        '2026-12-07T09-00-00Z_2026-12-07T09-00-00Z.jsonl',
                                        '2026-12-08T09-00-00Z.jsonl.part'])

    def test_a_reading_cut_off_by_a_power_cut_is_left_out_and_the_next_one_starts_a_line(self):
        self.write('2026-12-08T09-00-00Z.jsonl.part', self.reading('2026-12-08T09:00:00+00:00', 1),
                   tail='{"time": "2026-12-08T09:00:5')
        with self.assertLogs('pi_tracker.history', 'WARNING'):
            keeper = self.keeper(save=True)
        self.record(keeper, 2)
        client = FakeClient()
        with self.assertLogs('pi_tracker.history', 'WARNING') as logs:
            keeper.back_online(client)
            sent = keeper.saved()
            keeper.send_saved(client, sent)
        self.assertIn('left out a reading that was cut off', logs.output[0])
        self.assertEqual([r[FIELD] for r in client.published[0][1]['readings']], [1, 2])
        self.assertEqual(client.published[1][0], 'bike1/history/saved')
        self.assertEqual([r[FIELD] for r in client.published[1][1]['readings']], [1, 2])
        self.assertEqual((client.published[1][1]['part'], client.published[1][1]['parts']), (1, 1))

    def test_a_stray_file_sorted_last_doesnt_stop_the_newest_outage_carrying_on(self):
        self.write('2026-12-08T09-00-00Z.jsonl.part', self.reading('2026-12-08T09:00:00+00:00', 1))
        self.write('zz.jsonl.part')
        with self.assertLogs('pi_tracker.history', 'INFO'):
            keeper = self.keeper(save=True)
        self.record(keeper, 2)
        self.assertEqual(self.files(), ['2026-12-08T09-00-00Z.jsonl.part', 'zz.jsonl.part'])
        self.assertEqual(len(self.lines('2026-12-08T09-00-00Z.jsonl.part')), 2)

    def test_a_file_with_another_name_is_left_alone(self):
        self.write('notes.jsonl.part')
        with self.assertLogs('pi_tracker.history', 'WARNING'):
            keeper = self.keeper(save=True)
        self.assertEqual(keeper.saved(), [])
        self.assertEqual(self.files(), ['notes.jsonl.part'])


class SavedTest(HistoryTestCase):
    def setUp(self):
        super().setUp()
        self.write('2026-12-08T08-00-00Z_2026-12-08T09-00-00Z.jsonl', self.reading('2026-12-08T08:00:00+00:00', 1),
                   self.reading('2026-12-08T09:00:00+00:00', 2))
        self.write('2026-12-08T10-00-00Z_2026-12-08T11-00-00Z.jsonl', self.reading('2026-12-08T10:00:00+00:00', 3))
        self.write('2026-12-09T01-00-00Z.jsonl.part', self.reading('2026-12-09T01:00:00+00:00', 4),
                   self.reading('2026-12-09T02:00:00+00:00', 5))
        self.write('README.txt')
        self.mono = 0.0
        self.keeper_ = history.History([FIELD], directory=self.folder, clock=lambda: self.mono)

    def starts(self, *bounds):
        return [outage.start.strftime('%d %H') for outage in self.keeper_.saved(*bounds)]

    def test_the_outages_that_reach_into_the_range_oldest_first(self):
        self.assertEqual(self.starts(), ['08 08', '08 10', '09 01'])
        self.assertEqual(self.starts(*history.time_range('2026-12-08')), ['08 08', '08 10'])
        self.assertEqual(self.starts(*history.time_range('2026-12-08T10:30')), ['08 10'])
        self.assertEqual(self.starts(*history.time_range('2026-12-08T09:00', '2026-12-08T10:00')), ['08 08', '08 10'])
        self.assertEqual(self.starts(*history.time_range('2026-12-08T09:00:01', '2026-12-08T09:59:59')), [])
        self.assertEqual(self.starts(*history.time_range('2026-12-09T01:30')), ['09 01'])

    def test_one_still_going_on_counts_up_to_its_last_reading(self):
        self.assertEqual(self.keeper_.saved()[-1].end, datetime.datetime(2026, 12, 9, 2, 0, tzinfo=UTC))
        self.assertEqual(self.starts(*history.time_range('2026-12-09T02:00:01', '2026-12-10')), [])

    def test_each_counts_its_readings_in_the_range(self):
        self.assertEqual([outage.readings for outage in self.keeper_.saved()], [2, 1, 2])
        self.assertEqual([outage.readings for outage in self.keeper_.saved(*history.time_range('2026-12-08T08:30'))],
                         [1, 1])

    def test_without_saving_there_are_none_and_no_folder_is_listed(self):
        with mock.patch('os.listdir', side_effect=AssertionError('a folder was listed')):
            self.assertEqual(history.History([FIELD]).saved(), [])

    def test_the_list(self):
        client = FakeClient()
        self.assertEqual(self.keeper_.publish_list(client, self.keeper_.saved()), 0)
        self.assertEqual(client.published, [('bike1/history/list', [
            {'file': '2026-12-08T08-00-00Z_2026-12-08T09-00-00Z.jsonl', 'start': '2026-12-08T08:00:00+00:00',
             'end': '2026-12-08T09:00:00+00:00', 'readings': 2},
            {'file': '2026-12-08T10-00-00Z_2026-12-08T11-00-00Z.jsonl', 'start': '2026-12-08T10:00:00+00:00',
             'end': '2026-12-08T11:00:00+00:00', 'readings': 1},
            {'file': '2026-12-09T01-00-00Z.jsonl.part', 'start': '2026-12-09T01:00:00+00:00',
             'end': '2026-12-09T02:00:00+00:00', 'readings': 2},
        ], 1, False)])

    def test_without_the_folder_there_are_none(self):
        keeper = history.History([FIELD], directory=os.path.join(self.state, 'nothing here'))
        self.assertEqual(keeper.saved(), [])


class PartsTest(HistoryTestCase):
    """send_saved(): two outages of 4 readings, in parts of 2."""

    def setUp(self):
        super().setUp()
        for hour in (8, 10):
            self.write(f'2026-12-08T{hour:02}-00-00Z_2026-12-08T{hour:02}-00-15Z.jsonl',
                       *[self.reading(f'2026-12-08T{hour:02}:00:{second:02}+00:00', second) for second in (0, 5, 10, 15)])
        self.keeper_ = history.History([FIELD], directory=self.folder, part_readings=2)

    @staticmethod
    def parts(client):
        return [(topic, sent['part'], sent['parts'], sent['start'][11:], sent['end'][11:],
                 [reading[FIELD] for reading in sent['readings']], retain) for topic, sent, qos, retain in client.published]

    def test_each_outage_goes_in_parts_numbered_across_them_all_not_retained(self):
        client = FakeClient()
        self.assertEqual(self.keeper_.send_saved(client, self.keeper_.saved()), (4, 4))
        self.assertEqual(self.parts(client), [
            ('bike1/history/saved', 1, 4, '08:00:00+00:00', '08:00:15+00:00', [0, 5], False),
            ('bike1/history/saved', 2, 4, '08:00:00+00:00', '08:00:15+00:00', [10, 15], False),
            ('bike1/history/saved', 3, 4, '10:00:00+00:00', '10:00:15+00:00', [0, 5], False),
            ('bike1/history/saved', 4, 4, '10:00:00+00:00', '10:00:15+00:00', [10, 15], False)])

    def test_only_the_readings_in_the_range_go(self):
        first, last = history.time_range('2026-12-08T08:00:05', '2026-12-08T10:00:00')
        outages = self.keeper_.saved(first, last)
        self.assertEqual([outage.readings for outage in outages], [3, 1])
        client = FakeClient()
        self.assertEqual(self.keeper_.send_saved(client, outages, first, last), (3, 3))
        self.assertEqual([(part, readings) for _, part, _, _, _, readings, _ in self.parts(client)],
                         [(1, [5, 10]), (2, [15]), (3, [0])])

    def test_sending_stops_at_the_first_refused_part(self):
        client = FakeClient(refuse_after=2)
        with self.assertLogs('pi_tracker.history', 'WARNING') as logs:
            self.assertEqual(self.keeper_.send_saved(client, self.keeper_.saved()), (2, 4))
        self.assertEqual(len(client.published), 2)
        self.assertIn('Publishing part 3 of 4 on history/saved failed: 4', logs.output[0])


class TimeRangeTest(unittest.TestCase):
    def test_a_date_is_its_whole_day(self):
        self.assertEqual(history.time_range('2026-12-08'),
                         (datetime.datetime(2026, 12, 8, tzinfo=UTC),
                          datetime.datetime(2026, 12, 8, 23, 59, 59, 999999, tzinfo=UTC)))
        self.assertEqual(history.time_range('2026-12-08', '2026-12-09')[1],
                         datetime.datetime(2026, 12, 9, 23, 59, 59, 999999, tzinfo=UTC))

    def test_a_time_is_utc_unless_it_has_an_offset(self):
        ten = datetime.datetime(2026, 12, 8, 10, 0, tzinfo=UTC)
        for text in ('2026-12-08T10:00', '2026-12-08T10:00:00', '2026-12-08T10:00Z', '2026-12-08T12:00+02:00',
                     '2026-12-08T10-00-00Z'):
            with self.subTest(text):
                self.assertEqual(history.time_range(text, text), (ten, ten))

    def test_without_to_the_range_ends_with_froms_day(self):
        self.assertEqual(history.time_range('2026-12-08T10:00'),
                         (datetime.datetime(2026, 12, 8, 10, 0, tzinfo=UTC),
                          datetime.datetime(2026, 12, 8, 23, 59, 59, 999999, tzinfo=UTC)))
        # FROM's own day: at +02:00 it ends at 22:00 UTC
        self.assertEqual(history.time_range('2026-12-08T10:00+02:00')[1],
                         datetime.datetime(2026, 12, 8, 21, 59, 59, 999999, tzinfo=UTC))

    def test_to_as_a_time_is_that_time_and_as_a_date_the_end_of_its_day(self):
        self.assertEqual(history.time_range('2026-12-08', '2026-12-08T12:00')[1],
                         datetime.datetime(2026, 12, 8, 12, 0, tzinfo=UTC))
        self.assertEqual(history.time_range('2026-12-08T10:00', '2026-12-09')[1],
                         datetime.datetime(2026, 12, 9, 23, 59, 59, 999999, tzinfo=UTC))

    def test_to_before_from_is_refused(self):
        with self.assertRaisesRegex(ValueError, r'^2026-12-07 is before 2026-12-08\.$'):
            history.time_range('2026-12-08', '2026-12-07')

    def test_what_isnt_a_date_or_time_is_refused_with_examples(self):
        with self.assertRaisesRegex(ValueError, r"^can't read yesterday as a date or a time: 2026-12-08, or "):
            history.time_range('yesterday')


class FromSettingsTest(HistoryTestCase):
    def build(self, **values):
        return history.from_settings(settings.HistorySettings(**values), self.state, ('alarm_state', FIELD))

    def test_an_unknown_field_is_logged_and_left_out(self):
        with self.assertLogs('pi_tracker.history', 'WARNING') as logs:
            keeper = self.build(fields=['alarm_state', 'power_management.battery_curent'])
        self.assertIn("'power_management.battery_curent' isn't a telemetry field, left out", logs.output[0])
        self.assertEqual(keeper.fields, ('alarm_state',))

    def test_without_fields_or_without_send_and_save_it_is_off(self):
        with self.assertLogs('pi_tracker.history', 'INFO') as logs:
            self.assertIsNone(self.build(fields=['nonsense']))
            self.assertIsNone(self.build(send=False, save=False))
        self.assertIn('History off: no fields to keep', logs.output[1])
        self.assertIn('History off: history.send and history.save are both off', logs.output[2])

    def test_save_puts_the_files_in_the_state_folder(self):
        keeper = self.build(send=False, save=True)
        self.assertTrue(keeper.saves)
        keeper.back_online(FakeClient())  # no start-up grace
        keeper.record({FIELD: 1})
        self.assertEqual(len(os.listdir(self.folder)), 1)
        self.assertFalse(self.build().saves)

    def test_send_off_keeps_nothing_in_memory(self):
        keeper = self.build(send=False, save=True)
        keeper.back_online(FakeClient())
        keeper.record({FIELD: 1})
        client = FakeClient()
        keeper.back_online(client)
        self.assertEqual(client.published, [])

    def test_the_limits_come_from_the_settings(self):
        keeper = self.build(save=True, max_readings=10, part_readings=20, max_send_readings=30)
        self.assertEqual((keeper._readings.maxlen, keeper.part_readings, keeper.max_send_readings), (10, 20, 30))

    def test_limits_below_one_give_their_defaults(self):
        with self.assertLogs('pi_tracker.history', 'WARNING') as logs:
            keeper = self.build(max_readings=0, part_readings=-1, max_send_readings=0)
        self.assertEqual(logs.output, [
            'WARNING:pi_tracker.history:history.max_readings should be at least 1, not 0; using 2000',
            'WARNING:pi_tracker.history:history.part_readings should be at least 1, not -1; using 2000',
            'WARNING:pi_tracker.history:history.max_send_readings should be at least 1, not 0; using 50000'])
        self.assertEqual((keeper._readings.maxlen, keeper.part_readings, keeper.max_send_readings), (2000, 2000, 50000))


if __name__ == '__main__':
    unittest.main()

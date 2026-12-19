import bz2
import datetime
import json
import os
import tempfile
import threading
import types
import unittest
from unittest import mock

from pi_tracker import history, settings
from pi_tracker.failure_log import FailureLog

UTC = datetime.timezone.utc
START = datetime.datetime(2026, 12, 8, 10, 0, tzinfo=UTC)
DAY = '2026-12-08.jsonl'
FIELD = 'power_management.battery_current'
BIKE = 'bike_battery.current_a'
ARMED = {'alarm': 'armed', 'link': 'offline', 'bike_battery': 'on'}
DISARMED = dict(ARMED, alarm='disarmed')


def reading(time, value, field=FIELD):
    return {'time': time, field: value}


def state_line(time, state):
    return {'state': state, 'time': time}


def ms(moment):
    return moment.isoformat(timespec='milliseconds')


def values(lines):
    """A file's or a part's lines, short: the state for a state line, the value for a reading."""
    return [line['state'] if 'state' in line else line[FIELD] for line in lines]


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
        self.state_dir = tmp.name
        self.folder = os.path.join(tmp.name, 'history')
        self.archive = os.path.join(self.folder, 'archive')
        self.when = START
        self.mono = 0.0
        self.online = False
        self.state = dict(ARMED)

    def tearDown(self):
        settings.current = self.saved

    def now(self):
        return self.when

    def tick(self, seconds=5):
        self.when += datetime.timedelta(seconds=seconds)

    def disk(self, fields=(FIELD,), enabled=False, **limits):
        """A DiskLog that archives at once, in the test's thread."""
        return history.DiskLog(self.folder, fields, enabled=enabled, state=lambda: dict(self.state),
                               run=lambda task: task(), **limits)

    def keeper(self, disk=None, outage=None, settled=True):
        """A History; settled: past its start-up grace."""
        keeper = history.History(disk, outage, now=self.now, clock=lambda: self.mono, online=lambda: self.online)
        if settled:
            self.mono += history.STARTUP_GRACE_S
        return keeper

    def record(self, keeper, *currents):
        """A reading of FIELD each 5 s."""
        for current in currents:
            keeper.record({FIELD: current})
            self.tick()

    def files(self, folder=None):
        folder = folder or self.folder
        return sorted(os.listdir(folder)) if os.path.isdir(folder) else []

    def lines(self, name):
        with open(os.path.join(self.folder, name)) as f:
            return [json.loads(line) for line in f]

    def write(self, name, *lines, tail=''):
        os.makedirs(self.folder, exist_ok=True)
        with open(os.path.join(self.folder, name), 'w') as f:
            f.write(''.join(json.dumps(line) + '\n' for line in lines) + tail)


class OutageMemoryTest(HistoryTestCase):
    def test_offline_its_fields_are_kept_and_go_out_once_back_in_one_retained_message(self):
        keeper = self.keeper(outage=history.OutageMemory([FIELD]))
        keeper.record({FIELD: 420, BIKE: 3.2})
        self.tick()
        keeper.record({FIELD: 430})
        client = FakeClient()
        keeper.back_online(client)
        self.assertEqual(client.published, [('bike1/history', {
            'start': '2026-12-08T10:00:00+00:00', 'end': '2026-12-08T10:00:05+00:00',
            'readings': [reading('2026-12-08T10:00:00.000+00:00', 420),
                         reading('2026-12-08T10:00:05.000+00:00', 430)]}, 1, True)])
        keeper.back_online(client)
        self.assertEqual(len(client.published), 1)  # once

    def test_online_nothing_is_kept(self):
        self.online = True
        keeper = self.keeper(outage=history.OutageMemory([FIELD]))
        self.record(keeper, 1)
        client = FakeClient()
        keeper.back_online(client)
        self.assertEqual(client.published, [])

    def test_a_reading_without_its_fields_is_not_kept(self):
        keeper = self.keeper(outage=history.OutageMemory([FIELD]))
        keeper.record({BIKE: 3.2})
        client = FakeClient()
        keeper.back_online(client)
        self.assertEqual(client.published, [])

    def test_each_outage_sends_only_its_own_readings(self):
        keeper = self.keeper(outage=history.OutageMemory([FIELD]))
        client = FakeClient()
        self.record(keeper, 1, 2)
        keeper.back_online(client)
        self.record(keeper, 3)
        keeper.back_online(client)
        self.assertEqual([values(payload['readings']) for _, payload, _, _ in client.published], [[1, 2], [3]])
        self.assertEqual(client.published[1][1]['start'], '2026-12-08T10:00:10+00:00')

    def test_a_refused_message_is_kept_for_the_next_round(self):
        keeper = self.keeper(outage=history.OutageMemory([FIELD]))
        self.record(keeper, 1, 2)
        with self.assertLogs('pi_tracker.history', 'WARNING') as logs:
            keeper.back_online(FakeClient(rc=4))
        self.assertIn('Publishing the 2 readings kept while offline failed (4); the next round tries again',
                      logs.output[0])
        client = FakeClient()
        keeper.back_online(client)
        self.assertEqual(values(client.published[0][1]['readings']), [1, 2])

    def test_a_publish_that_raises_keeps_everything(self):
        keeper = self.keeper(outage=history.OutageMemory([FIELD]))
        self.record(keeper, 1)
        with self.assertLogs('pi_tracker.history', 'WARNING') as logs:
            keeper.back_online(FakeClient(error=RuntimeError('socket gone')))
        self.assertIn('socket gone', logs.output[0])
        client = FakeClient()
        keeper.back_online(client)
        self.assertEqual(values(client.published[0][1]['readings']), [1])

    def test_when_full_the_oldest_go_with_one_warning(self):
        keeper = self.keeper(outage=history.OutageMemory([FIELD], max_readings=3))
        with self.assertLogs('pi_tracker.history', 'WARNING') as logs:
            self.record(keeper, 1, 2, 3, 4, 5)
        self.assertEqual(logs.output,
                         ['WARNING:pi_tracker.history:3 readings kept while offline: from now on the oldest go'])
        client = FakeClient()
        keeper.back_online(client)
        payload = client.published[0][1]
        self.assertEqual(values(payload['readings']), [3, 4, 5])
        self.assertEqual(payload['start'], '2026-12-08T10:00:00+00:00')  # the outage's, before its first reading

    def test_after_sending_a_full_outage_the_next_one_warns_again(self):
        keeper = self.keeper(outage=history.OutageMemory([FIELD], max_readings=1))
        with self.assertLogs('pi_tracker.history', 'WARNING'):
            self.record(keeper, 1, 2)
        keeper.back_online(FakeClient())
        with self.assertLogs('pi_tracker.history', 'WARNING'):
            self.record(keeper, 3, 4)

    def test_times_are_utc_by_default(self):
        keeper = history.History(outage=history.OutageMemory([FIELD]), online=lambda: False)
        keeper.back_online(FakeClient())  # no start-up grace
        keeper.record({FIELD: 1})
        client = FakeClient()
        keeper.back_online(client)
        self.assertTrue(client.published[0][1]['readings'][0]['time'].endswith('+00:00'))

    def test_going_offline_is_logged_once_with_what_is_kept_and_saved(self):
        keeper = self.keeper(disk=self.disk([BIKE]), outage=history.OutageMemory([FIELD]))
        with self.assertLogs('pi_tracker.history', 'INFO') as logs:
            self.record(keeper, 1, 2)
        self.assertEqual(logs.output, [f'INFO:pi_tracker.history:Offline: keeping {FIELD} to send once back; '
                                       f'saving {BIKE} in {self.folder}'])

    def test_with_the_disk_log_on_all_the_time_only_the_outage_memory_is_news(self):
        keeper = self.keeper(disk=self.disk([BIKE], enabled=True), outage=history.OutageMemory([FIELD]))
        with self.assertLogs('pi_tracker.history', 'INFO') as logs:
            self.record(keeper, 1)
        self.assertEqual(logs.output, [f'INFO:pi_tracker.history:Offline: keeping {FIELD} to send once back'])


class StartupGraceTest(HistoryTestCase):
    def test_right_after_a_start_offline_is_not_an_outage_yet(self):
        keeper = self.keeper(disk=self.disk(), outage=history.OutageMemory([FIELD]), settled=False)
        self.mono = history.STARTUP_GRACE_S - 1
        self.record(keeper, 1)
        client = FakeClient()
        keeper.back_online(client)
        self.assertEqual(client.published, [])
        self.assertEqual(self.files(), [])

    def test_after_the_grace_it_is(self):
        keeper = self.keeper(disk=self.disk(), outage=history.OutageMemory([FIELD]), settled=False)
        self.mono = history.STARTUP_GRACE_S
        self.record(keeper, 1)
        client = FakeClient()
        keeper.back_online(client)
        self.assertEqual(len(client.published), 1)
        self.assertEqual(self.files(), [DAY])

    def test_once_connected_offline_is_an_outage_at_once(self):
        keeper = self.keeper(outage=history.OutageMemory([FIELD]), settled=False)
        keeper.back_online(FakeClient())
        self.record(keeper, 1)
        client = FakeClient()
        keeper.back_online(client)
        self.assertEqual(len(client.published), 1)


class WantedTest(HistoryTestCase):
    def test_the_fields_record_keeps_now(self):
        disk = self.disk([BIKE, FIELD])
        keeper = self.keeper(disk=disk, outage=history.OutageMemory([FIELD, 'alarm_state']))
        self.online = True
        self.assertEqual(keeper.wanted(), [])
        disk.enabled = True
        self.assertEqual(keeper.wanted(), [BIKE, FIELD])
        self.online = False
        self.assertEqual(keeper.wanted(), [BIKE, FIELD, 'alarm_state'])
        disk.enabled = False
        self.assertEqual(keeper.wanted(), [BIKE, FIELD, 'alarm_state'])  # the disk log saves during an outage


class DiskLogTest(HistoryTestCase):
    def test_off_it_saves_only_during_an_outage(self):
        keeper = self.keeper(disk=self.disk())
        self.online = True
        self.record(keeper, 1)
        self.assertEqual(self.files(), [])
        self.online = False
        self.record(keeper, 2)
        self.assertEqual(self.files(), [DAY])
        self.assertEqual(self.lines(DAY), [state_line('2026-12-08T10:00:05.000+00:00', ARMED),
                                           reading('2026-12-08T10:00:05.000+00:00', 2)])

    def test_on_it_saves_all_the_time(self):
        self.online = True
        keeper = self.keeper(disk=self.disk(enabled=True))
        self.record(keeper, 1, 2)
        self.assertEqual(values(self.lines(DAY)), [ARMED, 1, 2])

    def test_only_its_fields_go_in_and_a_reading_without_any_is_not_saved(self):
        keeper = self.keeper(disk=self.disk([FIELD, BIKE], enabled=True))
        keeper.record({BIKE: 3.2, 'alarm_state': 1})
        keeper.record({'alarm_state': 1})
        self.assertEqual(self.lines(DAY)[1:], [reading('2026-12-08T10:00:00.000+00:00', 3.2, BIKE)])

    def test_a_state_line_at_the_top_and_wherever_the_state_changed(self):
        keeper = self.keeper(disk=self.disk(enabled=True))
        self.record(keeper, 1, 2)
        self.state['alarm'] = 'disarmed'
        self.record(keeper, 3)
        self.state['link'] = 'online'
        self.record(keeper, 4, 5)
        lines = self.lines(DAY)
        self.assertEqual(values(lines), [ARMED, 1, 2, DISARMED, 3, dict(DISARMED, link='online'), 4, 5])
        self.assertEqual(lines[3], state_line('2026-12-08T10:00:10.000+00:00', DISARMED))  # the reading's time

    def test_a_file_a_day_utc_each_starting_with_the_state(self):
        self.when = datetime.datetime(2026, 12, 8, 23, 59, 58, tzinfo=UTC)
        keeper = self.keeper(disk=self.disk(enabled=True))
        self.record(keeper, 1, 2)
        self.assertEqual(self.files(), [DAY, '2026-12-09.jsonl'])
        self.assertEqual(values(self.lines(DAY)), [ARMED, 1])
        self.assertEqual(self.lines('2026-12-09.jsonl'), [state_line('2026-12-09T00:00:03.000+00:00', ARMED),
                                                         reading('2026-12-09T00:00:03.000+00:00', 2)])

    @mock.patch.object(history, 'MB', 100)
    def test_past_max_file_mb_the_day_goes_on_in_a_next_file(self):
        keeper = self.keeper(disk=self.disk(enabled=True, max_file_mb=3))  # 300 bytes here
        self.record(keeper, 1, 2, 3, 4, 5)
        self.assertEqual(self.files(), [DAY, '2026-12-08_2.jsonl', '2026-12-08_3.jsonl'])
        self.assertEqual([values(self.lines(name)) for name in self.files()],
                         [[ARMED, 1, 2], [ARMED, 3, 4], [ARMED, 5]])
        for name in self.files():
            self.assertLessEqual(os.path.getsize(os.path.join(self.folder, name)), 300)

    def test_after_a_restart_the_days_newest_file_goes_on_with_the_state_first(self):
        for name in (DAY, '2026-12-08_9.jsonl', '2026-12-08_10.jsonl'):
            self.write(name, state_line('2026-12-08T09:00:00.000+00:00', DISARMED),
                       reading('2026-12-08T09:00:00.000+00:00', 0))
        keeper = self.keeper(disk=self.disk(enabled=True))
        self.record(keeper, 7)
        self.assertEqual(self.files(), [DAY, '2026-12-08_10.jsonl', '2026-12-08_9.jsonl'])
        self.assertEqual(values(self.lines('2026-12-08_10.jsonl')), [DISARMED, 0, ARMED, 7])

    @mock.patch.object(history, 'MB', 100)
    def test_after_a_restart_a_full_file_is_not_carried_on(self):
        self.write(DAY, *[reading('2026-12-08T09:00:00.000+00:00', 0)] * 4)  # past 300 bytes
        keeper = self.keeper(disk=self.disk(enabled=True, max_file_mb=3))
        self.record(keeper, 7)
        self.assertEqual(self.files(), [DAY, '2026-12-08_2.jsonl'])
        self.assertEqual(values(self.lines('2026-12-08_2.jsonl')), [ARMED, 7])

    def test_a_line_cut_off_by_a_power_cut_is_ended_first(self):
        self.write(DAY, reading('2026-12-08T09:00:00.000+00:00', 0), tail='{"time": "2026-12-08T09:00:05')
        keeper = self.keeper(disk=self.disk(enabled=True))
        self.record(keeper, 7)
        with open(os.path.join(self.folder, DAY)) as f:
            texts = f.read().splitlines()
        self.assertEqual(texts[1], '{"time": "2026-12-08T09:00:05')
        self.assertEqual([json.loads(text) for text in texts[2:]],
                         [state_line('2026-12-08T10:00:00.000+00:00', ARMED),
                          reading('2026-12-08T10:00:00.000+00:00', 7)])

    def test_when_the_folder_cant_be_written_it_is_logged_once_and_the_outage_memory_still_works(self):
        with open(self.folder, 'w'):
            pass  # a file where the folder should be
        keeper = self.keeper(disk=self.disk(), outage=history.OutageMemory([FIELD]))
        with self.assertLogs('pi_tracker.history', 'ERROR') as logs:
            self.record(keeper, 1, 2)
        self.assertEqual(sum('Saving the history failed' in line for line in logs.output), 1)
        client = FakeClient()
        keeper.back_online(client)
        self.assertEqual(values(client.published[0][1]['readings']), [1, 2])

    def test_after_a_failed_write_it_starts_over_with_the_state(self):
        keeper = self.keeper(disk=self.disk(enabled=True))
        self.record(keeper, 1)
        with mock.patch.object(history, 'open', side_effect=OSError('disk full'), create=True), \
                self.assertLogs('pi_tracker.history', 'ERROR'):
            self.record(keeper, 2)
        with self.assertLogs('pi_tracker.history', 'INFO') as logs:
            self.record(keeper, 3)
        self.assertIn('Saving the history works again after 1 failures', logs.output[0])
        self.assertEqual(values(self.lines(DAY)), [ARMED, 1, ARMED, 3])

    def test_files_with_other_names_are_left_alone(self):
        others = ['2026-12-01T10-02-10Z_2026-12-01T11-01-20Z.jsonl', '2026-12-01T10-02-10Z.jsonl.part',
                  '2026-13-45.jsonl', 'notes.txt']
        for name in others:
            self.write(name, reading('2026-12-01T10:00:00.000+00:00', 0))
        disk = self.disk(enabled=True, keep_days=1)
        keeper = self.keeper(disk=disk)
        self.record(keeper, 7)
        self.assertEqual(self.files(), sorted(others + [DAY]))
        self.assertEqual([entry['file'] for entry in disk.summary()], [DAY])


class ArchiveTest(HistoryTestCase):
    def test_days_older_than_keep_days_are_compressed_into_archive_and_go(self):
        lines = [state_line('2026-11-08T00:00:00.000+00:00', ARMED), reading('2026-11-08T00:00:00.000+00:00', 1)]
        for name in ('2026-11-07.jsonl', '2026-11-07_2.jsonl', '2026-11-08.jsonl', '2026-11-09.jsonl',
                     '2026-12-07.jsonl'):
            self.write(name, *lines)
        with open(os.path.join(self.folder, '2026-11-08.jsonl'), 'rb') as f:
            original = f.read()
        with self.assertLogs('pi_tracker.history', 'INFO') as logs, \
                mock.patch.object(history.bz2, 'open', wraps=bz2.open) as compress:
            self.disk(keep_days=30).archive_old(START.date())  # 2026-11-09 to today stay
        self.assertEqual({call.kwargs['compresslevel'] for call in compress.call_args_list}, {9})  # bzip2's best
        self.assertEqual(self.files(), ['2026-11-09.jsonl', '2026-12-07.jsonl', 'archive'])
        self.assertEqual(self.files(self.archive),
                         ['2026-11-07.jsonl.bz2', '2026-11-07_2.jsonl.bz2', '2026-11-08.jsonl.bz2'])
        with bz2.open(os.path.join(self.archive, '2026-11-08.jsonl.bz2')) as f:
            self.assertEqual(f.read(), original)
        self.assertEqual(len(logs.output), 3)
        self.assertIn(f"Archived {os.path.join(self.folder, '2026-11-07.jsonl')} in "
                      f"{os.path.join(self.archive, '2026-11-07.jsonl.bz2')}", logs.output[0])

    def test_once_a_day_and_not_while_it_still_runs(self):
        runs = []
        disk = history.DiskLog(self.folder, [FIELD], run=runs.append)
        today = START.date()
        disk.archive_old(today)
        disk.archive_old(today)
        disk.archive_old(today + datetime.timedelta(days=1))  # the first one is still going
        self.assertEqual(len(runs), 1)
        runs[0]()
        disk.archive_old(today + datetime.timedelta(days=1))
        self.assertEqual(len(runs), 2)
        runs[1]()
        disk.archive_old(today + datetime.timedelta(days=1))  # done for that day
        self.assertEqual(len(runs), 2)

    def test_it_runs_with_each_reading_also_while_nothing_is_saved(self):
        self.write('2026-11-01.jsonl', reading('2026-11-01T10:00:00.000+00:00', 0))
        self.online = True
        keeper = self.keeper(disk=self.disk())
        with self.assertLogs('pi_tracker.history', 'INFO'):
            self.record(keeper, 1)
        self.assertEqual(self.files(), ['archive'])

    def test_the_file_being_written_stays(self):
        disk = self.disk(enabled=True, keep_days=1)
        keeper = self.keeper(disk=disk)
        self.record(keeper, 1)
        disk.archive_old(START.date() + datetime.timedelta(days=5))  # as if the clock had gone back to today
        self.assertEqual(self.files(), [DAY])

    def test_an_archive_already_there_is_kept_and_the_file_stays(self):
        self.write('2026-11-01.jsonl', reading('2026-11-01T10:00:00.000+00:00', 0))
        os.makedirs(self.archive)
        with open(os.path.join(self.archive, '2026-11-01.jsonl.bz2'), 'wb') as f:
            f.write(b'older')
        with self.assertLogs('pi_tracker.history', 'WARNING') as logs:
            self.disk().archive_old(START.date())
        self.assertIn('2026-11-01.jsonl.bz2 is archived already, so', logs.output[0])
        self.assertEqual(self.files(), ['2026-11-01.jsonl', 'archive'])
        with open(os.path.join(self.archive, '2026-11-01.jsonl.bz2'), 'rb') as f:
            self.assertEqual(f.read(), b'older')

    def test_one_cut_short_by_a_power_cut_is_done_again(self):
        self.write('2026-11-01.jsonl', reading('2026-11-01T10:00:00.000+00:00', 0))
        os.makedirs(self.archive)
        with open(os.path.join(self.archive, '2026-11-01.jsonl.bz2.part'), 'wb') as f:
            f.write(b'half')
        with self.assertLogs('pi_tracker.history', 'INFO'):
            self.disk().archive_old(START.date())
        self.assertEqual(self.files(self.archive), ['2026-11-01.jsonl.bz2'])
        with bz2.open(os.path.join(self.archive, '2026-11-01.jsonl.bz2'), 'rt') as f:
            self.assertEqual(values(json.loads(line) for line in f), [0])

    def test_a_file_that_cant_be_archived_is_logged_and_stays(self):
        self.write('2026-11-01.jsonl', reading('2026-11-01T10:00:00.000+00:00', 0))
        with open(self.archive, 'w'):
            pass  # a file where the archive folder should be
        with self.assertLogs('pi_tracker.history', 'ERROR') as logs:
            self.disk().archive_old(START.date())
        self.assertIn("Can't archive " + os.path.join(self.folder, '2026-11-01.jsonl'), logs.output[0])
        self.assertEqual(self.files(), ['2026-11-01.jsonl', 'archive'])

    def test_in_a_thread_of_its_own_at_the_lowest_priority(self):
        done = threading.Event()
        seen = []

        def task():
            seen.append(threading.current_thread())
            done.set()

        with mock.patch.object(history.os, 'setpriority') as setpriority:
            history._in_background(task)
            self.assertTrue(done.wait(5))
        setpriority.assert_called_once_with(os.PRIO_PROCESS, seen[0].native_id, 19)
        self.assertEqual(seen[0].name, 'history-archive')
        self.assertTrue(seen[0].daemon)

    def test_a_priority_that_cant_be_lowered_doesnt_stop_it(self):
        done = threading.Event()
        with mock.patch.object(history.os, 'setpriority', side_effect=PermissionError('no')):
            history._in_background(done.set)
            self.assertTrue(done.wait(5))


class SendTest(HistoryTestCase):
    """Two days: the state changes on the first, and the second starts with the same state again."""

    def setUp(self):
        super().setUp()
        self.write('2026-12-07.jsonl',
                   state_line('2026-12-07T23:00:00.000+00:00', ARMED),
                   reading('2026-12-07T23:00:00.000+00:00', 1),
                   reading('2026-12-07T23:30:00.000+00:00', 2),
                   state_line('2026-12-07T23:40:00.000+00:00', DISARMED),
                   reading('2026-12-07T23:40:00.000+00:00', 3))
        self.write(DAY,
                   state_line('2026-12-08T00:00:00.000+00:00', DISARMED),
                   reading('2026-12-08T00:00:00.000+00:00', 4),
                   reading('2026-12-08T00:10:00.000+00:00', 5))
        self.log = self.disk(part_readings=2)

    def test_count_counts_the_readings_in_the_range(self):
        self.assertEqual(self.log.count(*history.time_range('2026-12-07', '2026-12-08'), at_most=100), 5)
        self.assertEqual(self.log.count(*history.time_range('2026-12-07T23:30', '2026-12-08T00:00'), at_most=100), 3)
        self.assertEqual(self.log.count(*history.time_range('2026-12-06'), at_most=100), 0)

    def test_count_stops_past_at_most(self):
        self.assertEqual(self.log.count(*history.time_range('2026-12-07', '2026-12-08'), at_most=2), 3)

    def test_parts_numbered_across_the_files_not_retained_each_starting_with_the_state(self):
        client = FakeClient()
        self.assertEqual(self.log.send(client, *history.time_range('2026-12-07', '2026-12-08'), 5), (3, 3))
        self.assertEqual([(topic, qos, retain) for topic, _, qos, retain in client.published],
                         [('bike1/history/saved', 1, False)] * 3)
        parts = [payload for _, payload, _, _ in client.published]
        self.assertEqual([(part['part'], part['parts'], part['start'], part['end']) for part in parts],
                         [(n, 3, '2026-12-07T00:00:00+00:00', '2026-12-08T23:59:59+00:00') for n in (1, 2, 3)])
        self.assertEqual([values(part['readings']) for part in parts],
                         [[ARMED, 1, 2], [DISARMED, 3, 4], [DISARMED, 5]])
        # The second part shows the change, not the second file's top line; the third, the state at its reading
        self.assertEqual(parts[1]['readings'][0]['time'], '2026-12-07T23:40:00.000+00:00')
        self.assertEqual(parts[2]['readings'][0]['time'], '2026-12-08T00:00:00.000+00:00')

    def test_only_the_readings_in_the_range_go_after_the_state_they_had(self):
        client = FakeClient()
        self.assertEqual(self.log.send(client, *history.time_range('2026-12-07T23:30', '2026-12-07T23:45'), 2),
                         (1, 1))
        self.assertEqual(values(client.published[0][1]['readings']), [ARMED, 2, DISARMED, 3])

    def test_no_more_go_than_were_counted(self):
        client = FakeClient()
        self.assertEqual(self.log.send(client, *history.time_range('2026-12-07', '2026-12-08'), 3), (2, 2))
        self.assertEqual([values(payload['readings']) for _, payload, _, _ in client.published],
                         [[ARMED, 1, 2], [DISARMED, 3]])

    def test_fewer_than_counted_stop_it_short(self):
        os.remove(os.path.join(self.folder, DAY))  # archived after the count
        client = FakeClient()
        self.assertEqual(self.log.send(client, *history.time_range('2026-12-07', '2026-12-08'), 5), (2, 3))

    def test_sending_stops_at_the_first_refused_part(self):
        client = FakeClient(refuse_after=1)
        with self.assertLogs('pi_tracker.history', 'WARNING') as logs:
            self.assertEqual(self.log.send(client, *history.time_range('2026-12-07', '2026-12-08'), 5), (1, 3))
        self.assertIn('Publishing part 2 of 3 on history/saved failed: 4', logs.output[0])
        self.assertEqual(len(client.published), 1)

    def test_a_line_cut_off_is_left_out_counting_quietly_and_sending_with_a_warning(self):
        self.write('2026-12-06.jsonl', reading('2026-12-06T10:00:00.000+00:00', 0))
        with open(os.path.join(self.folder, '2026-12-06.jsonl'), 'r+') as f:
            text = f.read()
            f.seek(0)
            f.write('{"time": "2026-12-06T1\n' + text)  # before the reading, so sending gets to it
        first, last = history.time_range('2026-12-06')
        with self.assertNoLogs('pi_tracker.history', 'WARNING'):
            self.assertEqual(self.log.count(first, last, 100), 1)
        client = FakeClient()
        with self.assertLogs('pi_tracker.history', 'WARNING') as logs:
            self.log.send(client, first, last, 1)
        self.assertIn("left out a line that was cut off: '{\"time\": \"2026-12-06T1", logs.output[0])
        self.assertEqual(values(client.published[0][1]['readings']), [0])


class SummaryTest(HistoryTestCase):
    def setUp(self):
        super().setUp()
        self.write('2026-12-07.jsonl',
                   state_line('2026-12-07T23:00:00.000+00:00', ARMED),
                   reading('2026-12-07T23:00:00.000+00:00', 1),
                   state_line('2026-12-07T23:40:00.000+00:00', DISARMED),
                   reading('2026-12-07T23:40:00.000+00:00', 3))
        self.write(DAY,
                   state_line('2026-12-08T00:00:00.000+00:00', DISARMED),
                   reading('2026-12-08T00:00:00.000+00:00', 4),
                   reading('2026-12-08T00:10:00.000+00:00', 5),
                   reading('2026-12-08T00:20:00.000+00:00', 6))
        self.log = self.disk()

    def test_each_file_with_its_first_and_last_reading_and_how_many_readings_it_holds(self):
        self.assertEqual(self.log.summary(), [
            {'file': '2026-12-07.jsonl', 'start': '2026-12-07T23:00:00.000+00:00',
             'end': '2026-12-07T23:40:00.000+00:00', 'readings': 2},
            {'file': DAY, 'start': '2026-12-08T00:00:00.000+00:00', 'end': '2026-12-08T00:20:00.000+00:00',
             'readings': 3}])

    def test_the_range_picks_the_files_by_day(self):
        self.assertEqual([entry['file'] for entry in self.log.summary(*history.time_range('2026-12-08T00:15'))],
                         [DAY])
        self.assertEqual([entry['file'] for entry in self.log.summary(*history.time_range('2026-12-01', '2026-12-07'))],
                         ['2026-12-07.jsonl'])

    def test_without_the_folder_there_are_none(self):
        self.assertEqual(history.DiskLog(os.path.join(self.state_dir, 'none'), [FIELD]).summary(), [])

    def test_the_list_goes_out_on_history_list_not_retained(self):
        client = FakeClient()
        self.assertEqual(self.log.publish_list(client, [{'file': DAY}]), 0)
        self.assertEqual(client.published, [('bike1/history/list', [{'file': DAY}], 1, False)])

    def test_counting_works_across_the_chunks_it_reads(self):
        path = os.path.join(self.folder, DAY)
        for size in range(1, 12):
            with self.subTest(size), mock.patch.object(history, 'MB', size):
                self.assertEqual(history._count(path), 3)

    def test_a_state_line_cut_off_at_the_end_is_not_a_reading(self):
        self.write('2026-12-09.jsonl', state_line('2026-12-09T00:00:00.000+00:00', ARMED),
                   reading('2026-12-09T00:00:00.000+00:00', 1), tail='{"state": {"al')
        self.assertEqual(history._count(os.path.join(self.folder, '2026-12-09.jsonl')), 1)

    def test_a_file_without_readings_has_no_times(self):
        self.write('2026-12-09.jsonl', state_line('2026-12-09T00:00:00.000+00:00', ARMED))
        self.assertEqual(self.log.summary(*history.time_range('2026-12-09'))[0],
                         {'file': '2026-12-09.jsonl', 'start': None, 'end': None, 'readings': 0})


class TimeRangeTest(unittest.TestCase):
    def test_a_date_is_its_whole_day(self):
        self.assertEqual(history.time_range('2026-12-08'),
                         (datetime.datetime(2026, 12, 8, tzinfo=UTC),
                          datetime.datetime(2026, 12, 8, 23, 59, 59, 999999, tzinfo=UTC)))
        self.assertEqual(history.time_range('2026-12-08', '2026-12-09')[1],
                         datetime.datetime(2026, 12, 9, 23, 59, 59, 999999, tzinfo=UTC))

    def test_a_time_is_utc_unless_it_has_an_offset(self):
        ten = datetime.datetime(2026, 12, 8, 10, 0, tzinfo=UTC)
        for text in ('2026-12-08T10:00', '2026-12-08T10:00:00', '2026-12-08T10:00Z', '2026-12-08T12:00+02:00'):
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
        for text in ('yesterday', ''):
            with self.subTest(text), self.assertRaisesRegex(ValueError, rf"^can't read {text} as a date or a time: "
                                                                        r"2026-12-08, or 2026-12-08T10:00 \(UTC"):
                history.time_range(text)


class FromSettingsTest(HistoryTestCase):
    KNOWN = ('alarm_state', FIELD, BIKE)

    def build(self, **sections):
        return history.from_settings(sections.get('history', settings.HistorySettings()),
                                     sections.get('outage', settings.OutageSettings()), self.state_dir, self.KNOWN)

    def test_by_default_the_disk_log_saves_during_outages_and_the_outage_memory_is_on(self):
        with self.assertLogs('pi_tracker.history', 'INFO') as logs:
            keeper = self.build()
        self.assertEqual((keeper.disk.directory, keeper.disk.fields, keeper.disk.enabled),
                         (self.folder, (BIKE, FIELD), False))
        self.assertEqual(keeper.outage.fields, (FIELD,))
        self.assertEqual(logs.output, [
            f'INFO:pi_tracker.history:History: saving {BIKE}, {FIELD} in {self.folder} during outages',
            f'INFO:pi_tracker.history:History: keeping {FIELD} while offline, to send once back'])

    def test_enabled_saves_all_the_time(self):
        keeper = self.build(history=settings.HistorySettings(enabled=True))
        self.assertTrue(keeper.disk.enabled)

    def test_an_unknown_field_is_logged_and_left_out(self):
        with self.assertLogs('pi_tracker.history', 'WARNING') as logs:
            keeper = self.build(history=settings.HistorySettings(fields=['alarm_state', 'bike_battery.curent_a']),
                                outage=settings.OutageSettings(fields=['power_management.battery_curent', FIELD]))
        self.assertEqual(logs.output, [
            "WARNING:pi_tracker.history:history.fields: 'bike_battery.curent_a' isn't a telemetry field, left out",
            "WARNING:pi_tracker.history:outage.fields: 'power_management.battery_curent' isn't a telemetry field, "
            "left out"])
        self.assertEqual((keeper.disk.fields, keeper.outage.fields), (('alarm_state',), (FIELD,)))

    def test_without_fields_each_is_off_and_without_both_there_is_none(self):
        self.assertIsNone(self.build(history=settings.HistorySettings(fields=[])).disk)
        with self.assertLogs('pi_tracker.history', 'WARNING'):
            self.assertIsNone(self.build(outage=settings.OutageSettings(fields=['nonsense'])).outage)
        self.assertIsNone(self.build(outage=settings.OutageSettings(enabled=False)).outage)
        with self.assertLogs('pi_tracker.history', 'INFO') as logs:
            self.assertIsNone(self.build(history=settings.HistorySettings(fields=[]),
                                         outage=settings.OutageSettings(enabled=False)))
        self.assertEqual(logs.output, ['INFO:pi_tracker.history:History off: no fields to save or keep'])

    def test_the_limits_come_from_the_settings(self):
        keeper = self.build(history=settings.HistorySettings(max_file_mb=2, keep_days=3, part_readings=20,
                                                             max_send_readings=30),
                            outage=settings.OutageSettings(max_readings=10))
        disk = keeper.disk
        self.assertEqual((disk._max_bytes, disk._keep_days, disk.part_readings, disk.max_send_readings),
                         (2 * 1024 * 1024, 3, 20, 30))
        self.assertEqual(keeper.outage._readings.maxlen, 10)

    def test_limits_below_one_give_their_defaults(self):
        with self.assertLogs('pi_tracker.history', 'WARNING') as logs:
            keeper = self.build(history=settings.HistorySettings(max_file_mb=0, keep_days=0, part_readings=-1,
                                                                 max_send_readings=0),
                                outage=settings.OutageSettings(max_readings=0))
        self.assertEqual(logs.output, [
            'WARNING:pi_tracker.history:history.max_file_mb should be at least 1, not 0; using 50',
            'WARNING:pi_tracker.history:history.keep_days should be at least 1, not 0; using 30',
            'WARNING:pi_tracker.history:history.part_readings should be at least 1, not -1; using 2000',
            'WARNING:pi_tracker.history:history.max_send_readings should be at least 1, not 0; using 50000',
            'WARNING:pi_tracker.history:outage.max_readings should be at least 1, not 0; using 2000'])
        disk = keeper.disk
        self.assertEqual((disk._max_bytes, disk._keep_days, disk.part_readings, disk.max_send_readings),
                         (50 * 1024 * 1024, 30, 2000, 50000))
        self.assertEqual(keeper.outage._readings.maxlen, 2000)


class RecordTest(unittest.TestCase):
    def test_it_goes_to_the_history_if_there_is_one(self):
        with mock.patch.object(history, 'current', None):
            history.record({FIELD: 1})
        keeper = mock.Mock()
        with mock.patch.object(history, 'current', keeper):
            history.record({FIELD: 1})
        keeper.record.assert_called_once_with({FIELD: 1})

    def test_a_failure_is_logged_not_raised(self):
        keeper = mock.Mock()
        keeper.record.side_effect = RuntimeError('a bug')
        with mock.patch.object(history, 'current', keeper), \
                mock.patch.object(history, '_record_failures', FailureLog('Keeping the history', history.log)), \
                self.assertLogs('pi_tracker.history', 'ERROR') as logs:
            history.record({FIELD: 1})
        self.assertIn('Keeping the history failed', logs.output[0])

    def test_a_messages_values_as_fields(self):
        self.assertEqual(history.fields_of('thermistor.AIN0', {'temperature_c': 21.5, 'voltage_v': 1.2}),
                         {'thermistor.AIN0.temperature_c': 21.5, 'thermistor.AIN0.voltage_v': 1.2})


if __name__ == '__main__':
    unittest.main()

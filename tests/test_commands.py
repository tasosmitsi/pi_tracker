import json
import os
import pathlib
import re
import tempfile
import unittest
from unittest import mock

from pi_tracker import commands, history, settings
from pi_tracker.tracking import gps
from tests.test_history import FakeClient


class CheckTest(unittest.TestCase):
    def test_a_command_without_arguments_takes_none(self):
        command = commands.Command(lambda mqtt_client: None)
        self.assertIsNone(command.check([]))
        self.assertEqual(command.check(['x']), 'takes no arguments')

    def test_arguments_in_brackets_are_optional(self):
        command = commands.Command(lambda mqtt_client, *args: None, 'FROM [TO]')
        self.assertEqual(command.check([]), 'takes FROM [TO]')
        self.assertIsNone(command.check(['a']))
        self.assertIsNone(command.check(['a', 'b']))
        self.assertEqual(command.check(['a', 'b', 'c']), 'takes FROM [TO]')

    def test_all_optional(self):
        command = commands.Command(lambda mqtt_client, *args: None, '[FROM] [TO]')
        self.assertIsNone(command.check([]))
        self.assertIsNone(command.check(['a', 'b']))
        self.assertEqual(command.check(['a', 'b', 'c']), 'takes [FROM] [TO]')


class ReadmeTest(unittest.TestCase):
    def test_the_readme_lists_every_command_and_no_other(self):
        readme = (pathlib.Path(__file__).resolve().parent.parent / 'README.md').read_text()
        section = readme.split('\n## Commands\n', 1)[1].split('\n## ', 1)[0]
        listed = set()
        for line in section.splitlines():
            if line.startswith('| `'):
                listed.update(name.split()[0] for name in re.findall(r'`([^`]+)`', line.split('|')[1]))
        self.assertEqual(listed, set(commands.COMMANDS))


class GpsCommandsTest(unittest.TestCase):
    def setUp(self):
        self.addCleanup(setattr, gps, 'current', gps.current)
        self.switched = []

    def gps(self, has_modem=True):
        return mock.Mock(switch=lambda on: self.switched.append(on) or has_modem)

    def test_gps_on_and_gps_off_switch_it(self):
        gps.current = self.gps()
        commands.COMMANDS['gps_on'].run(None)
        commands.COMMANDS['gps_off'].run(None)
        self.assertEqual(self.switched, [True, False])

    def test_without_a_modem_they_say_so(self):
        gps.current = self.gps(has_modem=False)
        with self.assertRaisesRegex(commands.CommandError, r"^there's no modem right now\.$"):
            commands.COMMANDS['gps_on'].run(None)

    def test_without_the_gps_they_say_so(self):
        gps.current = None
        with self.assertRaisesRegex(commands.CommandError, r"^the GPS isn't running\.$"):
            commands.COMMANDS['gps_off'].run(None)

    def test_a_retained_copy_is_refused(self):
        self.assertFalse(commands.COMMANDS['gps_on'].retained or commands.COMMANDS['gps_off'].retained)


class HistoryCommandsTest(unittest.TestCase):
    def setUp(self):
        self.saved = settings.current, history.current
        settings.current = settings.Settings(mqtt=settings.MqttSettings(client_id='bike1', qos=1))
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        state = {'alarm': 'armed', 'link': 'online', 'bike_battery': 'on'}
        for day, hours in (('2026-12-07', ('22', '23')), ('2026-12-08', ('08', '09', '10', '11'))):
            with open(os.path.join(tmp.name, f'{day}.jsonl'), 'w') as f:
                f.write(json.dumps({'state': state, 'time': f'{day}T{hours[0]}:00:00.000+00:00'}) + '\n')
                for hour in hours:
                    f.write(json.dumps({'time': f'{day}T{hour}:00:00.000+00:00', 'alarm_state': 1}) + '\n')
        history.current = history.History(history.DiskLog(tmp.name, ['alarm_state'], part_readings=2,
                                                          run=lambda task: task()))
        self.client = FakeClient()

    def tearDown(self):
        settings.current, history.current = self.saved

    def run_command(self, name, *args, client=None):
        commands.COMMANDS[name].run(client or self.client, *args)

    def sent(self):
        """Each part: topic, part, parts, start and end, its readings' hours (a state line as 'state'), retained."""
        return [(topic, payload['part'], payload['parts'], payload['start'], payload['end'],
                 ['state' if 'state' in line else line['time'][8:13] for line in payload['readings']], retain)
                for topic, payload, qos, retain in self.client.published]

    def test_send_history_sends_a_days_saved_readings_in_parts_not_retained(self):
        self.run_command('send_history', '2026-12-08')
        day = ('2026-12-08T00:00:00+00:00', '2026-12-08T23:59:59+00:00')
        self.assertEqual(self.sent(), [('bike1/history/saved', 1, 2, *day, ['state', '08T08', '08T09'], False),
                                       ('bike1/history/saved', 2, 2, *day, ['state', '08T10', '08T11'], False)])

    def test_send_history_from_to_sends_only_the_readings_between_across_the_days(self):
        self.run_command('send_history', '2026-12-07T23:00', '2026-12-08T09:30')
        span = ('2026-12-07T23:00:00+00:00', '2026-12-08T09:30:00+00:00')
        self.assertEqual(self.sent(), [('bike1/history/saved', 1, 2, *span, ['state', '07T23', '08T08'], False),
                                       ('bike1/history/saved', 2, 2, *span, ['state', '08T09'], False)])

    def test_send_history_without_readings_in_the_range_says_so(self):
        with self.assertRaisesRegex(commands.CommandError, r"^there are no saved readings from "
                                    r"2026-12-06T00:00:00\+00:00 to 2026-12-06T23:59:59\+00:00\.$"):
            self.run_command('send_history', '2026-12-06')

    def test_more_than_max_send_readings_is_refused_and_nothing_goes(self):
        history.current.disk.max_send_readings = 3
        with self.assertRaisesRegex(commands.CommandError, r"^there are more than history.max_send_readings \(3\) "
                                    r"saved readings from 2026-12-08T00:00:00\+00:00 to 2026-12-08T23:59:59\+00:00: "
                                    r"ask for less\.$"):
            self.run_command('send_history', '2026-12-08')
        self.assertEqual(self.client.published, [])
        history.current.disk.max_send_readings = 4
        self.run_command('send_history', '2026-12-08')
        self.assertEqual(len(self.client.published), 2)

    def test_wrong_times_are_refused(self):
        with self.assertRaisesRegex(commands.CommandError, r"^can't read monday as a date or a time"):
            self.run_command('send_history', 'monday')
        with self.assertRaisesRegex(commands.CommandError, r"^2026-12-07 is before 2026-12-08\.$"):
            self.run_command('list_history', '2026-12-08', '2026-12-07')

    def test_when_sending_fails_it_says_how_many_parts_went(self):
        with self.assertLogs('pi_tracker.history', 'WARNING'), \
                self.assertRaisesRegex(commands.CommandError, r"^only 1 of the 2 parts went out; try again\.$"):
            self.run_command('send_history', '2026-12-08', client=FakeClient(refuse_after=1))

    def test_a_folder_that_cant_be_read_is_an_error_not_a_crash(self):
        with mock.patch('os.listdir', side_effect=PermissionError(13, 'Permission denied')):
            for name, args in (('send_history', ('2026-12-08',)), ('list_history', ())):
                with self.subTest(name), self.assertRaisesRegex(
                        commands.CommandError, r"^the history can't be read: \[Errno 13\] Permission denied"):
                    self.run_command(name, *args)

    def test_list_history_lists_the_day_files_all_or_from_the_range(self):
        self.run_command('list_history')
        self.run_command('list_history', '2026-12-08T10:30')
        self.assertEqual([(topic, [(entry['file'], entry['readings']) for entry in payload])
                          for topic, payload, qos, retain in self.client.published],
                         [('bike1/history/list', [('2026-12-07.jsonl', 2), ('2026-12-08.jsonl', 4)]),
                          ('bike1/history/list', [('2026-12-08.jsonl', 4)])])

    def test_a_list_that_did_not_go_out_says_so(self):
        with self.assertRaisesRegex(commands.CommandError, r"^the list didn't go out \(4\); try again\.$"):
            self.run_command('list_history', client=FakeClient(rc=4))

    def test_without_history_fields_there_is_nothing_to_send_or_list(self):
        for keeper in (None, history.History(outage=history.OutageMemory(['alarm_state']))):
            history.current = keeper
            for name, args in (('send_history', ('2026-12-08',)), ('list_history', ())):
                with self.subTest(keeper=keeper, command=name), self.assertRaisesRegex(
                        commands.CommandError, r"^nothing is saved: history.fields is empty in config.yml\.$"):
                    self.run_command(name, *args)

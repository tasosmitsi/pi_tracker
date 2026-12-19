import json
import os
import pathlib
import re
import tempfile
import unittest
from unittest import mock

from pi_tracker import commands, history, settings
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


class HistoryCommandsTest(unittest.TestCase):
    def setUp(self):
        self.saved = settings.current, history.current
        settings.current = settings.Settings(mqtt=settings.MqttSettings(client_id='bike1', qos=1))
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        for first, last in (('08', '09'), ('10', '11')):
            with open(os.path.join(tmp.name, f'2026-12-08T{first}-00-00Z_2026-12-08T{last}-00-00Z.jsonl'), 'w') as f:
                for hour in (first, last):
                    f.write(json.dumps({'time': f'2026-12-08T{hour}:00:00+00:00', 'alarm_state': 0}) + '\n')
        history.current = history.History(['alarm_state'], directory=tmp.name)
        self.client = FakeClient()

    def tearDown(self):
        settings.current, history.current = self.saved

    def run_command(self, name, *args, client=None):
        commands.COMMANDS[name].run(client or self.client, *args)

    def sent(self):
        return [(topic, payload['part'], payload['parts'], payload['start'][11:16], len(payload['readings']), retain)
                for topic, payload, qos, retain in self.client.published]

    def test_send_history_sends_a_days_saved_readings_in_parts_not_retained(self):
        self.run_command('send_history', '2026-12-08')
        self.assertEqual(self.sent(), [('bike1/history/saved', 1, 2, '08:00', 2, False),
                                       ('bike1/history/saved', 2, 2, '10:00', 2, False)])

    def test_send_history_from_to_sends_only_the_readings_between(self):
        self.run_command('send_history', '2026-12-08T09:00', '2026-12-08T10:59')
        self.assertEqual(self.sent(), [('bike1/history/saved', 1, 2, '08:00', 1, False),
                                       ('bike1/history/saved', 2, 2, '10:00', 1, False)])

    def test_send_history_without_readings_in_the_range_says_so(self):
        with self.assertRaisesRegex(commands.CommandError, r"^there are no saved readings from "
                                    r"2026-12-07T00:00:00\+00:00 to 2026-12-07T23:59:59\+00:00\.$"):
            self.run_command('send_history', '2026-12-07')

    def test_more_than_max_send_readings_is_refused_and_nothing_goes(self):
        history.current.max_send_readings = 3
        with self.assertRaisesRegex(commands.CommandError, r"^there are 4 saved readings from 2026-12-08T00:00:00"
                                    r"\+00:00 to 2026-12-08T23:59:59\+00:00, more than history.max_send_readings "
                                    r"\(3\): ask for less\.$"):
            self.run_command('send_history', '2026-12-08')
        self.assertEqual(self.client.published, [])
        history.current.max_send_readings = 4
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
                        commands.CommandError, r"^the saved outages can't be read: \[Errno 13\] Permission denied"):
                    self.run_command(name, *args)

    def test_list_history_lists_all_or_those_in_range_with_their_readings_in_it(self):
        self.run_command('list_history')
        self.run_command('list_history', '2026-12-08T10:30')
        self.assertEqual([(topic, [(outage['file'][:13], outage['readings']) for outage in payload])
                          for topic, payload, qos, retain in self.client.published],
                         [('bike1/history/list', [('2026-12-08T08', 2), ('2026-12-08T10', 2)]),
                          ('bike1/history/list', [('2026-12-08T10', 1)])])

    def test_a_list_that_did_not_go_out_says_so(self):
        with self.assertRaisesRegex(commands.CommandError, r"^the list didn't go out \(4\); try again\.$"):
            self.run_command('list_history', client=FakeClient(rc=4))

    def test_without_saving_there_is_nothing_to_send_or_list(self):
        for keeper in (None, history.History(['alarm_state'])):
            history.current = keeper
            for name, args in (('send_history', ('2026-12-08',)), ('list_history', ())):
                with self.subTest(keeper=keeper, command=name), self.assertRaisesRegex(
                        commands.CommandError, r"^no outages are saved: history.save is off in config.yml\.$"):
                    self.run_command(name, *args)

import pathlib
import re
import unittest

from pi_tracker import commands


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

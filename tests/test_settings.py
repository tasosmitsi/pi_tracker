import os
import tempfile
import unittest

from pi_tracker import settings

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class LoadTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.dir.name, 'config.yml')

    def tearDown(self):
        self.dir.cleanup()

    def write(self, text):
        with open(self.path, 'w') as f:
            f.write(text)

    def test_missing_file_gives_the_defaults(self):
        with self.assertLogs('pi_tracker.settings', 'WARNING'):
            loaded = settings.load(self.path)
        self.assertEqual(loaded, settings.Settings())

    def test_given_values_override_and_the_rest_keep_their_defaults(self):
        self.write('mqtt:\n  host: example.duckdns.org\n  port: 8883\n')
        loaded = settings.load(self.path)
        self.assertEqual(loaded.mqtt.host, 'example.duckdns.org')
        self.assertEqual(loaded.mqtt.port, 8883)
        self.assertEqual(loaded.mqtt.client_id, 'pi0w')
        self.assertEqual(loaded.intervals, settings.IntervalSettings())

    def test_unknown_key_is_reported_and_ignored(self):
        self.write('mqtt:\n  hots: typo\n')
        with self.assertLogs('pi_tracker.settings', 'WARNING') as logs:
            loaded = settings.load(self.path)
        self.assertIn('mqtt.hots', logs.output[0])
        self.assertEqual(loaded.mqtt, settings.MqttSettings())

    def test_wrong_type_keeps_the_default(self):
        self.write('mqtt:\n  port: "4433"\n  retain: 1\n')
        with self.assertLogs('pi_tracker.settings', 'WARNING') as logs:
            loaded = settings.load(self.path)
        self.assertEqual(len(logs.output), 2)
        self.assertEqual(loaded.mqtt.port, 4433)
        self.assertIs(loaded.mqtt.retain, False)

    def test_true_is_not_accepted_as_a_number(self):
        self.write('intervals:\n  telemetry_s: true\n')
        with self.assertLogs('pi_tracker.settings', 'WARNING'):
            loaded = settings.load(self.path)
        self.assertEqual(loaded.intervals.telemetry_s, 5)

    def test_whole_number_is_accepted_where_a_float_is_expected(self):
        self.write('intervals:\n  sensor_loop_s: 2\n')
        loaded = settings.load(self.path)
        self.assertEqual(loaded.intervals.sensor_loop_s, 2.0)
        self.assertIsInstance(loaded.intervals.sensor_loop_s, float)

    def test_broken_yaml_gives_the_defaults(self):
        self.write('mqtt: [unclosed\n')
        with self.assertLogs('pi_tracker.settings', 'ERROR'):
            loaded = settings.load(self.path)
        self.assertEqual(loaded, settings.Settings())

    def test_empty_file_gives_the_defaults(self):
        self.write('')
        self.assertEqual(settings.load(self.path), settings.Settings())

    def test_section_that_is_not_a_mapping_gives_its_defaults(self):
        self.write('mqtt: 42\nintervals:\n  telemetry_s: 10\n')
        with self.assertLogs('pi_tracker.settings', 'ERROR'):
            loaded = settings.load(self.path)
        self.assertEqual(loaded.mqtt, settings.MqttSettings())
        self.assertEqual(loaded.intervals.telemetry_s, 10)

    def test_by_default_the_history_saves_during_outages_and_the_outage_memory_is_on(self):
        self.assertEqual(settings.Settings().history, settings.HistorySettings(
            enabled=False, fields=['bike_battery.current_a', 'power_management.battery_current'], max_file_mb=50,
            keep_days=30, part_readings=2000, max_send_readings=50000))
        self.assertEqual(settings.Settings().outage, settings.OutageSettings(
            enabled=True, fields=['power_management.battery_current'], max_readings=2000))

    def test_history_fields_are_a_list(self):
        self.write('history:\n  fields:\n    - bike_battery.current_a\n    - alarm_state\n  enabled: true\n'
                   'outage:\n  fields: []\n')
        loaded = settings.load(self.path)
        self.assertEqual(loaded.history.fields, ['bike_battery.current_a', 'alarm_state'])
        self.assertTrue(loaded.history.enabled)
        self.assertEqual(loaded.outage.fields, [])

    def test_a_single_history_field_without_a_list_keeps_the_default(self):
        self.write('history:\n  fields: bike_battery.current_a\n')
        with self.assertLogs('pi_tracker.settings', 'WARNING') as logs:
            loaded = settings.load(self.path)
        self.assertIn('history.fields should be list', logs.output[0])
        self.assertEqual(loaded.history.fields, ['bike_battery.current_a', 'power_management.battery_current'])

    def test_the_config_yml_in_the_repo_loads_without_complaints(self):
        with self.assertNoLogs('pi_tracker.settings', 'WARNING'):
            settings.load(os.path.join(REPO, 'config.yml'))


if __name__ == '__main__':
    unittest.main()

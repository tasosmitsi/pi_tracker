import datetime
import json
import types
import unittest

from pi_tracker import power_history, settings

START = datetime.datetime(2026, 12, 7, 10, 0, tzinfo=datetime.timezone.utc)


class FakeClient:
    """Like paho's client: publish() answers with an rc, 0 when it took the message."""

    def __init__(self, refuse_from=None, error=None):
        self.published = []
        self.refuse_from = refuse_from  # from this many messages on, rc 4: not connected
        self.error = error

    def publish(self, topic, payload, qos=0, retain=False):
        if self.error:
            raise self.error
        if self.refuse_from is not None and len(self.published) >= self.refuse_from:
            return types.SimpleNamespace(rc=4)
        self.published.append((topic, json.loads(payload), qos, retain))
        return types.SimpleNamespace(rc=0)


class PowerHistoryTest(unittest.TestCase):
    def setUp(self):
        self.saved = settings.current
        # retain off, to show the history is retained anyway
        settings.current = settings.Settings(mqtt=settings.MqttSettings(client_id='bike1', qos=1, retain=False))
        self.rounds = 0
        self.history = power_history.PowerHistory(now=self.clock)

    def tearDown(self):
        settings.current = self.saved

    def clock(self):
        """A telemetry round every 50 s, a little past the second."""
        self.rounds += 1
        return START + datetime.timedelta(seconds=50 * self.rounds, microseconds=250000)

    def record(self, count):
        with self.assertLogs('pi_tracker.power_history', 'INFO'):
            for n in range(count):
                self.history.record(400 + n)

    def test_the_outage_goes_out_oldest_first_with_its_times_in_one_retained_message(self):
        with self.assertLogs('pi_tracker.power_history', 'INFO') as logs:
            self.history.record(410)
            self.history.record(420)
        self.assertIn('Offline: the battery current is kept for history/power_management', logs.output[0])
        client = FakeClient()
        with self.assertLogs('pi_tracker.power_history', 'INFO') as logs:
            self.assertEqual(self.history.send(client), 2)
        self.assertEqual(client.published, [('bike1/history/power_management', [
            {'time': '2026-12-07T10:00:50+00:00', 'battery_current': 410},
            {'time': '2026-12-07T10:01:40+00:00', 'battery_current': 420},
        ], 1, True)])
        self.assertIn('Sent 2 battery current readings', logs.output[0])
        self.assertEqual(len(self.history), 0)

    def test_times_are_utc_by_default(self):
        history = power_history.PowerHistory()
        with self.assertLogs('pi_tracker.power_history', 'INFO'):
            history.record(410)
            client = FakeClient()
            history.send(client)
        time = datetime.datetime.fromisoformat(client.published[0][1][0]['time'])
        self.assertEqual(time.utcoffset(), datetime.timedelta(0))
        self.assertLess(abs(datetime.datetime.now(datetime.timezone.utc) - time), datetime.timedelta(seconds=5))

    def test_a_long_outage_is_still_one_message_in_order(self):
        self.record(250)
        client = FakeClient()
        with self.assertLogs('pi_tracker.power_history', 'INFO'):
            self.assertEqual(self.history.send(client), 250)
        self.assertEqual(len(client.published), 1)
        self.assertEqual([r['battery_current'] for r in client.published[0][1]], list(range(400, 650)))

    def test_nothing_kept_sends_nothing(self):
        client = FakeClient()
        self.assertEqual(self.history.send(client), 0)
        self.assertEqual(client.published, [])

    def test_a_refused_message_is_kept_for_the_next_round(self):
        self.record(3)
        with self.assertLogs('pi_tracker.power_history', 'WARNING') as logs:
            self.assertEqual(self.history.send(FakeClient(refuse_from=0)), 0)
        self.assertIn('Publishing the 3 readings kept while offline failed (4)', logs.output[0])
        client = FakeClient()
        with self.assertLogs('pi_tracker.power_history', 'INFO'):
            self.assertEqual(self.history.send(client), 3)
        self.assertEqual(len(client.published[0][1]), 3)

    def test_a_publish_that_raises_keeps_everything(self):
        self.record(3)
        with self.assertLogs('pi_tracker.power_history', 'WARNING') as logs:
            self.assertEqual(self.history.send(FakeClient(error=ValueError('bad topic'))), 0)
        self.assertIn('bad topic', logs.output[0])
        self.assertEqual(len(self.history), 3)

    def test_when_full_the_oldest_go_with_one_warning(self):
        self.history = power_history.PowerHistory(max_readings=3, now=self.clock)
        with self.assertLogs('pi_tracker.power_history', 'INFO') as logs:
            for current in (1, 2, 3, 4, 5):
                self.history.record(current)
        warnings = [line for line in logs.output if line.startswith('WARNING')]
        self.assertEqual(len(warnings), 1)
        self.assertIn('3 battery current readings kept while offline: from now on the oldest go', warnings[0])
        client = FakeClient()
        with self.assertLogs('pi_tracker.power_history', 'INFO'):
            self.history.send(client)
        self.assertEqual([r['battery_current'] for r in client.published[0][1]], [3, 4, 5])

    def test_after_sending_a_full_history_the_next_one_warns_again(self):
        self.history = power_history.PowerHistory(max_readings=2, now=self.clock)
        for _ in range(2):
            with self.assertLogs('pi_tracker.power_history', 'WARNING'):
                for current in (1, 2, 3):
                    self.history.record(current)
            with self.assertLogs('pi_tracker.power_history', 'INFO'):
                self.history.send(FakeClient())

    def test_a_pijuice_error_is_kept_as_it_comes(self):
        with self.assertLogs('pi_tracker.power_history', 'INFO'):
            self.history.record('COMMUNICATION_ERROR')
        client = FakeClient()
        with self.assertLogs('pi_tracker.power_history', 'INFO'):
            self.history.send(client)
        self.assertEqual(client.published[0][1][0]['battery_current'], 'COMMUNICATION_ERROR')

    def test_after_sending_everything_the_next_outage_logs_again(self):
        self.record(1)
        with self.assertLogs('pi_tracker.power_history', 'INFO'):
            self.history.send(FakeClient())
        with self.assertLogs('pi_tracker.power_history', 'INFO') as logs:
            self.history.record(430)
        self.assertIn('Offline:', logs.output[0])

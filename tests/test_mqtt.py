import importlib.util
import json
import os
import tempfile
import types
import unittest
from unittest import mock

from pi_tracker import alarm, button, heater, history, settings
from pi_tracker.failure_log import FailureLog

# pi_tracker/net/mqtt.py needs paho-mqtt.
HAVE_PAHO = importlib.util.find_spec('paho') is not None

SUCCESS = types.SimpleNamespace(is_failure=False)
FAILURE = types.SimpleNamespace(is_failure=True)
NEW_SESSION = types.SimpleNamespace(session_present=False)  # like paho's ConnectFlags
RESUMED_SESSION = types.SimpleNamespace(session_present=True)


class FakeClient:
    def __init__(self):
        self.published = []
        self.subscribed = []
        self.calls = []  # in order: publish, wait, disconnect, loop_stop
        self.connected = True

    def is_connected(self):
        return self.connected

    def publish(self, topic, payload, qos=0, retain=False):
        self.published.append((topic, payload, qos, retain))
        self.calls.append('publish %s %s' % (topic, payload))
        return FakeMessageInfo(self.calls)

    def subscribe(self, topic, qos=0):
        self.subscribed.append((topic, qos))
        return 0, len(self.subscribed)  # like paho: (MQTT_ERR_SUCCESS, message id)

    def disconnect(self):
        self.calls.append('disconnect')

    def loop_stop(self):
        self.calls.append('loop_stop')


class FakeMessageInfo:
    def __init__(self, calls):
        self.calls = calls
        self.rc = 0  # paho's MQTT_ERR_SUCCESS

    def wait_for_publish(self, timeout=None):
        self.calls.append('wait')


class FakeMessage:
    def __init__(self, topic, payload, qos=1, retain=False):
        self.topic = topic
        self.payload = payload if isinstance(payload, bytes) else payload.encode()
        self.qos = qos
        self.retain = retain  # True when it comes from the broker's retained store


class FakeOutput:
    """Like a gpiozero DigitalOutputDevice."""

    def __init__(self):
        self.value = 0

    def on(self):
        self.value = 1

    def off(self):
        self.value = 0


@unittest.skipUnless(HAVE_PAHO, 'paho-mqtt is not installed')
class MqttTestCase(unittest.TestCase):
    def setUp(self):
        from pi_tracker.net import mqtt
        self.mqtt = mqtt
        self.saved = settings.current, alarm.current, mqtt._connection, heater.current, button.current, button._drop_asked
        settings.current = settings.Settings(mqtt=settings.MqttSettings(client_id='bike1', qos=0))
        alarm.current = alarm.AlarmState()
        heater.current = None
        button.current = None
        mqtt._connection = FailureLog('MQTT connect', mqtt.log)
        self.client = FakeClient()

    def tearDown(self):
        (settings.current, alarm.current, self.mqtt._connection, heater.current, button.current,
         button._drop_asked) = self.saved


class TopicsFollowTheSettingsTest(MqttTestCase):
    def test_published_topics_start_with_the_configured_client_id(self):
        self.mqtt.post_message(self.client, 'telemetry/x', 'v')
        self.assertEqual(self.client.published, [('bike1/telemetry/x', 'v', 0, False)])

    def test_commands_are_taken_from_the_configured_topic(self):
        self.mqtt.on_message(self.client, None, FakeMessage('bike1/command', 'arm_alarm'))
        self.assertEqual(alarm.current.state, alarm.ARMED)
        self.assertIn(('bike1/telemetry/alarm_state', 1, 0, False), self.client.published)

    def test_disarm_command_disarms(self):
        alarm.current.arm()
        self.mqtt.on_message(self.client, None, FakeMessage('bike1/command', 'disarm_alarm'))
        self.assertEqual(alarm.current.state, alarm.DISARMED)
        self.assertIn(('bike1/telemetry/alarm_state', 0, 0, False), self.client.published)

    def test_commands_on_another_prefix_are_rejected(self):
        with self.assertLogs('pi_tracker.net.mqtt', 'WARNING'):
            self.mqtt.on_message(self.client, None, FakeMessage('pi0w/command', 'arm_alarm'))
        self.assertEqual(alarm.current.state, alarm.DISARMED)
        self.assertEqual(self.client.published[0][0], 'bike1/errors')

    def test_commands_below_the_command_topic_are_rejected(self):
        # The subscription is command/#, so these arrive too
        with self.assertLogs('pi_tracker.net.mqtt', 'WARNING'):
            self.mqtt.on_message(self.client, None, FakeMessage('bike1/command/alarm', 'arm_alarm'))
        self.assertEqual(alarm.current.state, alarm.DISARMED)
        self.assertIn('Unknown topic', self.client.published[0][1])

    def test_subscribes_under_the_configured_client_id(self):
        self.mqtt.on_connect(self.client, None, NEW_SESSION, SUCCESS, None)
        self.assertEqual(self.client.subscribed, [('bike1/command/#', 1)])  # QoS 1, so the broker queues commands


class HeaterCommandsTest(MqttTestCase):
    def send(self, command, retain=False):
        self.mqtt.on_message(self.client, None, FakeMessage('bike1/command', command, retain=retain))

    def published_states(self):
        return [payload for topic, payload, qos, retain in self.client.published if topic == 'bike1/telemetry/heater']

    def test_each_command_switches_and_the_new_state_goes_out(self):
        heater.current = heater.SaddleHeater(FakeOutput(), FakeOutput())
        for command in ('heater_relay_on', 'heater_fet_on', 'heater_fet_off', 'heater_fet_on', 'heater_relay_off'):
            self.send(command)
        self.assertEqual(self.published_states(), [
            '{"relay": 1, "fet": 0, "thermostat": 0, "paused": 0}', '{"relay": 1, "fet": 1, "thermostat": 0, "paused": 0}',
            '{"relay": 1, "fet": 0, "thermostat": 0, "paused": 0}', '{"relay": 1, "fet": 1, "thermostat": 0, "paused": 0}',
            '{"relay": 0, "fet": 0, "thermostat": 0, "paused": 0}'])  # relay off took the FET off too
        self.assertEqual(self.client.published[-1], ('bike1/errors', '', 0, False))

    def test_heater_on_and_off_switch_the_thermostat(self):
        heater.current = heater.SaddleHeater(FakeOutput(), FakeOutput())
        self.send('heater_on')
        self.send('heater_off')
        self.assertEqual(self.published_states(), [
            '{"relay": 1, "fet": 0, "thermostat": 1, "paused": 0}', '{"relay": 0, "fet": 0, "thermostat": 0, "paused": 0}'])

    def test_a_retained_heater_on_is_ignored(self):
        heater.current = heater.SaddleHeater(FakeOutput(), FakeOutput())
        with self.assertLogs('pi_tracker.net.mqtt', 'WARNING'):
            self.send('heater_on', retain=True)
        self.assertEqual(heater.current.state(), {'relay': 0, 'fet': 0, 'thermostat': 0, 'paused': 0})

    def test_a_retained_command_is_ignored(self):
        # It would come back on every reconnect, and switch the heater on again after a restart
        heater.current = heater.SaddleHeater(FakeOutput(), FakeOutput())
        with self.assertLogs('pi_tracker.net.mqtt', 'WARNING'):
            self.send('heater_fet_on', retain=True)
        self.assertEqual(heater.current.state(), {'relay': 0, 'fet': 0, 'thermostat': 0, 'paused': 0})
        self.assertEqual([topic for topic, *rest in self.client.published], ['bike1/errors'])

    def test_every_heater_command_refuses_a_retained_copy(self):
        heater.current = heater.SaddleHeater(FakeOutput(), FakeOutput())
        for command in ('heater_on', 'heater_off', 'heater_relay_on', 'heater_relay_off', 'heater_fet_on', 'heater_fet_off'):
            with self.subTest(command), self.assertLogs('pi_tracker.net.mqtt', 'WARNING'):
                self.send(command, retain=True)
        self.assertEqual([topic for topic, *rest in self.client.published], ['bike1/errors'] * 6)

    def test_without_a_heater_the_commands_answer_with_an_error(self):
        with self.assertLogs('pi_tracker.net.mqtt', 'WARNING'):
            self.send('heater_relay_on')
        self.assertEqual(len(self.client.published), 1)
        self.assertEqual(self.client.published[0][0], 'bike1/errors')
        self.assertIn("no saddle heater", self.client.published[0][1])

    def test_while_the_bike_battery_is_off_switching_on_by_hand_is_refused(self):
        heater.current = heater.SaddleHeater(FakeOutput(), FakeOutput())
        heater.current.pause()
        with self.assertLogs('pi_tracker.net.mqtt', 'WARNING'):
            self.send('heater_relay_on')
        self.assertEqual(heater.current.state(), {'relay': 0, 'fet': 0, 'thermostat': 0, 'paused': 1})
        self.assertEqual(len(self.client.published), 1)
        self.assertEqual(self.client.published[0][0], 'bike1/errors')
        self.assertIn('the bike battery is off', self.client.published[0][1])

    def test_heater_on_while_the_bike_battery_is_off_waits_for_it(self):
        heater.current = heater.SaddleHeater(FakeOutput(), FakeOutput())
        heater.current.pause()
        with self.assertLogs('pi_tracker.actions', 'INFO') as logs:
            self.send('heater_on')
        self.assertIn('thermostat on, paused while the bike battery is off', logs.output[-1])
        self.assertEqual(self.published_states(), ['{"relay": 0, "fet": 0, "thermostat": 1, "paused": 1}'])
        self.assertEqual(self.client.published[-1], ('bike1/errors', '', 0, False))

    def test_arming_pauses_the_heater_and_disarming_carries_heater_on_on(self):
        heater.current = heater.SaddleHeater(FakeOutput(), FakeOutput())
        self.send('heater_on')
        self.send('arm_alarm')
        self.send('disarm_alarm')
        self.assertEqual(self.published_states(), [
            '{"relay": 1, "fet": 0, "thermostat": 1, "paused": 0}', '{"relay": 0, "fet": 0, "thermostat": 1, "paused": 1}',
            '{"relay": 1, "fet": 0, "thermostat": 1, "paused": 0}'])

    def test_while_armed_switching_on_by_hand_is_refused(self):
        heater.current = heater.SaddleHeater(FakeOutput(), FakeOutput())
        self.send('arm_alarm')
        del self.client.published[:]
        with self.assertLogs('pi_tracker.net.mqtt', 'WARNING'):
            self.send('heater_relay_on')
        self.assertEqual(heater.current.state(), {'relay': 0, 'fet': 0, 'thermostat': 0, 'paused': 1})
        self.assertEqual(len(self.client.published), 1)
        self.assertEqual(self.client.published[0][0], 'bike1/errors')
        self.assertIn('the alarm is armed', self.client.published[0][1])


class CommandDispatchTest(MqttTestCase):
    """Any command, through the table in pi_tracker/commands.py."""

    def setUp(self):
        super().setUp()
        from pi_tracker import commands
        self.commands = commands
        self.runs = []
        table = {
            'echo': commands.Command(lambda mqtt_client, *args: self.runs.append(args), '[A] [B]'),
            'refuse': commands.Command(self.refuse),
            'once': commands.Command(lambda mqtt_client: self.runs.append(()), retained=False),
        }
        patcher = mock.patch.dict(commands.COMMANDS, table)
        patcher.start()
        self.addCleanup(patcher.stop)

    def refuse(self, mqtt_client):
        raise self.commands.CommandError("it can't today.")

    def send(self, payload, retain=False):
        self.mqtt.on_message(self.client, None, FakeMessage('bike1/command', payload, retain=retain))

    def errors(self):
        return [payload for topic, payload, qos, retain in self.client.published if topic == 'bike1/errors']

    def test_the_arguments_reach_the_command_and_the_errors_are_cleared(self):
        self.send('echo  one two')
        self.assertEqual(self.runs, [('one', 'two')])
        self.assertEqual(self.errors(), [''])

    def test_spaces_and_a_line_break_around_a_command_are_fine(self):
        self.send(' arm_alarm\n')
        self.assertEqual(alarm.current.state, alarm.ARMED)

    def test_too_many_arguments_are_refused_and_nothing_runs(self):
        with self.assertLogs('pi_tracker.net.mqtt', 'WARNING'):
            self.send('echo 1 2 3')
            self.send('arm_alarm now')
        self.assertEqual(self.runs, [])
        self.assertEqual(alarm.current.state, alarm.DISARMED)
        self.assertEqual(self.errors(), [
            'Received message: echo 1 2 3 from topic: bike1/command, but echo takes [A] [B].',
            'Received message: arm_alarm now from topic: bike1/command, but arm_alarm takes no arguments.'])

    def test_a_command_that_refuses_says_why_on_errors(self):
        with self.assertLogs('pi_tracker.net.mqtt', 'WARNING') as logs:
            self.send('refuse')
        self.assertEqual(self.errors(), ["Received message: refuse from topic: bike1/command, but it can't today."])
        self.assertIn("but it can't today.", logs.output[0])
        self.assertEqual(len(self.client.published), 1)  # no states, and the error stays

    def test_a_retained_copy_runs_only_where_the_table_allows_it(self):
        self.send('echo', retain=True)
        with self.assertLogs('pi_tracker.net.mqtt', 'WARNING'):
            self.send('once', retain=True)
        self.assertEqual(self.runs, [()])
        self.assertIn('retained, so ignored', self.errors()[-1])

    def test_an_empty_or_unknown_command_is_refused(self):
        with self.assertLogs('pi_tracker.net.mqtt', 'WARNING'):
            self.send('')
            self.send('make_coffee')
        self.assertEqual([e.rsplit(', ', 1)[1] for e in self.errors()], ['Unknown command.', 'Unknown command.'])


class HistoryCommandTest(MqttTestCase):
    def test_send_history_through_the_command_topic(self):
        saved = history.current
        self.addCleanup(setattr, history, 'current', saved)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        with open(os.path.join(tmp.name, '2026-12-08.jsonl'), 'w') as f:
            f.write('{"time": "2026-12-08T10:00:00.000+00:00", "alarm_state": 0}\n')
        history.current = history.History(history.DiskLog(tmp.name, ['alarm_state']))
        self.mqtt.on_message(self.client, None, FakeMessage('bike1/command', 'send_history 2026-12-08'))
        self.assertEqual(self.client.published[0][0], 'bike1/history/saved')
        self.assertEqual(json.loads(self.client.published[0][1])['parts'], 1)
        self.assertEqual(self.client.published[0][3], False)  # not retained
        self.assertEqual(self.client.published[-1], ('bike1/errors', '', 0, False))
        with self.assertLogs('pi_tracker.net.mqtt', 'WARNING'):
            self.mqtt.on_message(self.client, None, FakeMessage('bike1/command', 'send_history 2026-12-08', retain=True))
        self.assertIn('retained, so ignored', self.client.published[-1][1])


class ConnectionTest(MqttTestCase):
    def test_starting_does_not_wait_for_the_broker(self):
        with mock.patch.object(self.mqtt.mqtt, 'Client') as client_class:
            client = self.mqtt.mqtt_ini()
        self.assertIs(client, client_class.return_value)
        client.reconnect_delay_set.assert_called_once_with(min_delay=1, max_delay=120)
        client.connect_async.assert_called_once()
        self.assertEqual(client.connect_async.call_args.args, ('192.168.178.203', 4433, 60))
        client.loop_start.assert_called_once_with()
        client.connect.assert_not_called()

    def test_nothing_is_published_while_disconnected(self):
        self.client.connected = False
        self.mqtt.post_message(self.client, 'telemetry/x', 'v')
        self.assertEqual(self.client.published, [])

    def test_failed_connections_are_logged_once_then_after_10(self):
        with self.assertLogs('pi_tracker.net.mqtt', 'ERROR') as logs:
            for _ in range(10):
                self.mqtt.on_connect_fail(self.client, None)
        self.assertEqual(len(logs.output), 2)
        self.assertIn("can't reach 192.168.178.203:4433", logs.output[0])
        self.assertIn('10 times in a row', logs.output[1])

    def test_a_refused_connection_is_logged_and_nothing_is_subscribed(self):
        with self.assertLogs('pi_tracker.net.mqtt', 'ERROR') as logs:
            self.mqtt.on_connect(self.client, None, NEW_SESSION, FAILURE, None)
        self.assertIn('the broker refused', logs.output[0])
        self.assertEqual(self.client.subscribed, [])

    def test_connecting_after_failures_is_logged(self):
        with self.assertLogs('pi_tracker.net.mqtt', 'INFO') as logs:
            self.mqtt.on_connect_fail(self.client, None)
            self.mqtt.on_connect(self.client, None, NEW_SESSION, SUCCESS, None)
        self.assertIn('works again after 1 failures', logs.output[-2])
        self.assertIn('Connected to the MQTT broker at 192.168.178.203:4433', logs.output[-1])

    def test_a_lost_connection_is_logged(self):
        with self.assertLogs('pi_tracker.net.mqtt', 'WARNING') as logs:
            self.mqtt.on_disconnect(self.client, None, None, FAILURE, None)
        self.assertIn('Lost the connection', logs.output[0])


class StatusTest(MqttTestCase):
    def test_the_last_will_says_offline_and_is_set_before_connecting(self):
        with mock.patch.object(self.mqtt.mqtt, 'Client'):
            client = self.mqtt.mqtt_ini()
        client.will_set.assert_called_once()
        args, kwargs = client.will_set.call_args
        self.assertEqual(args, ('bike1/status', 'offline'))
        self.assertEqual((kwargs['qos'], kwargs['retain']), (1, True))
        self.assertEqual(kwargs['properties'].WillDelayInterval, 30)
        calls = [name for name, args, kwargs in client.method_calls]
        self.assertLess(calls.index('will_set'), calls.index('connect_async'))

    def test_connecting_says_online(self):
        self.mqtt.on_connect(self.client, None, NEW_SESSION, SUCCESS, None)
        self.assertIn(('bike1/status', 'online', 1, True), self.client.published)

    def test_stopping_says_offline_before_disconnecting(self):
        self.mqtt.mqtt_stop(self.client)
        self.assertEqual(self.client.calls, ['publish bike1/status offline', 'wait', 'disconnect', 'loop_stop'])
        self.assertEqual(self.client.published, [('bike1/status', 'offline', 1, True)])

    def test_stopping_while_not_connected_just_stops(self):
        self.client.connected = False
        self.mqtt.mqtt_stop(self.client)
        self.assertEqual(self.client.calls, ['disconnect', 'loop_stop'])


class SessionTest(MqttTestCase):
    def test_the_session_is_kept_across_disconnects_and_restarts(self):
        with mock.patch.object(self.mqtt.mqtt, 'Client'):
            client = self.mqtt.mqtt_ini()
        kwargs = client.connect_async.call_args.kwargs
        self.assertIs(kwargs['clean_start'], False)
        self.assertEqual(kwargs['properties'].SessionExpiryInterval, 604800)

    def test_a_resumed_session_is_logged(self):
        with self.assertLogs('pi_tracker.net.mqtt', 'INFO') as logs:
            self.mqtt.on_connect(self.client, None, RESUMED_SESSION, SUCCESS, None)
        self.assertIn('(resumed session)', logs.output[0])

    def test_a_shorter_session_from_the_broker_is_logged(self):
        connack = types.SimpleNamespace(SessionExpiryInterval=7200)
        with self.assertLogs('pi_tracker.net.mqtt', 'WARNING') as logs:
            self.mqtt.on_connect(self.client, None, NEW_SESSION, SUCCESS, connack)
        self.assertIn('keeps the session for 7200 s, not 604800 s', logs.output[0])


class CallbackErrorsTest(MqttTestCase):
    def test_every_callback_is_wrapped(self):
        with mock.patch.object(self.mqtt.mqtt, 'Client'):
            client = self.mqtt.mqtt_ini()
        for name in ('on_connect', 'on_connect_fail', 'on_disconnect', 'on_subscribe', 'on_unsubscribe', 'on_message'):
            with self.subTest(name):
                self.assertIs(getattr(client, name).__wrapped__, getattr(self.mqtt, name))

    def test_a_failing_callback_is_logged_instead_of_raised(self):
        # The command that stopped paho's network thread: a payload that isn't UTF-8
        on_message = self.mqtt._log_errors(self.mqtt.on_message)
        with self.assertLogs('pi_tracker.net.mqtt', 'ERROR') as logs:
            on_message(self.client, None, FakeMessage('bike1/command', b'\xff\xfe'))
        self.assertIn('MQTT on_message failed', logs.output[0])
        self.assertIn('UnicodeDecodeError', logs.output[0])


if __name__ == '__main__':
    unittest.main()

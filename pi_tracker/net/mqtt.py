import fnmatch
import functools
import json
import logging
import ssl

import paho.mqtt.client as mqtt
from paho.mqtt.enums import MQTTProtocolVersion
from paho.mqtt.packettypes import PacketTypes
from paho.mqtt.properties import Properties

from pi_tracker import alarm, heater, settings
from pi_tracker.actions import arm_alarm, disarm_alarm, switch_heater_fet, switch_heater_relay, switch_heater_thermostat
from pi_tracker.failure_log import FailureLog

log = logging.getLogger(__name__)

# Broker details, client id, QoS and certificates come from config.yml (see pi_tracker/settings.py)

# Failed and refused connection attempts. paho retries by itself; this keeps the log short.
_connection = FailureLog('MQTT connect', log)

def mqtt_ini():
    cfg = settings.current.mqtt

    # Create an MQTT client instance
    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2,
                         client_id=cfg.client_id,
                         transport="websockets",
                         protocol=MQTTProtocolVersion.MQTTv5)
    
    # Connect to the MQTT broker using WebSockets
    client.ws_set_options(path=cfg.path)  # Set the WebSocket path

    # Set the client's certificate and key for mutual authentication
    client.tls_set(
        ca_certs=cfg.ca_certs,
        certfile=cfg.certfile,
        keyfile=cfg.keyfile,
        cert_reqs=ssl.CERT_REQUIRED,
        tls_version=ssl.PROTOCOL_TLS_CLIENT
    )

    client.tls_insecure_set(False)  # Set to False to verify server certificate
    
    client.on_connect = _log_errors(on_connect)
    client.on_connect_fail = _log_errors(on_connect_fail)
    client.on_disconnect = _log_errors(on_disconnect)
    client.on_subscribe = _log_errors(on_subscribe)
    client.on_unsubscribe = _log_errors(on_unsubscribe)
    client.on_message = _log_errors(on_message)

    # Last Will: the broker publishes this itself when the tracker vanishes without
    # disconnecting (power cut, theft, no coverage), within 1.5 x keepalive_s plus
    # will_delay_s. It skips it if the tracker is back within will_delay_s.
    # on_connect sets the status back to online.
    will = Properties(PacketTypes.WILLMESSAGE)
    will.WillDelayInterval = cfg.will_delay_s
    client.will_set(_status_topic(), 'offline', qos=1, retain=True, properties=will)

    # Keep the session when the connection drops, also across restarts: the broker
    # queues QoS 1 commands for us for up to session_expiry_s.
    session = Properties(PacketTypes.CONNECT)
    session.SessionExpiryInterval = cfg.session_expiry_s

    # Don't wait for the broker. paho connects in its own thread and keeps
    # retrying, waiting longer after each failure, also when a connection drops.
    client.reconnect_delay_set(min_delay=cfg.reconnect_min_s, max_delay=cfg.reconnect_max_s)
    client.connect_async(cfg.host, cfg.port, cfg.keepalive_s, clean_start=False, properties=session)
    client.loop_start()
    return client


def mqtt_stop(client):
    """Publish offline, disconnect and stop paho's thread. A clean disconnect doesn't trigger the Last Will."""
    if client.is_connected():
        try:
            client.publish(_status_topic(), 'offline', qos=1, retain=True).wait_for_publish(timeout=2)
        except Exception as e:
            log.warning("Couldn't publish the offline status: %s", e)
    client.disconnect()
    client.loop_stop()  # after disconnect(): paho's thread sends the DISCONNECT


def _status_topic():
    """Retained online/offline, for dashboards and alerts."""
    return settings.current.mqtt.client_id + '/status'


def _log_errors(callback):
    """`callback`, logging its exceptions instead of raising them: paho stops its network thread on an exception."""
    @functools.wraps(callback)
    def wrapper(*args):
        try:
            return callback(*args)
        except Exception:
            log.exception("MQTT %s failed", callback.__name__)
    return wrapper


def post_message(mqtt_client, publish_topic, publish_message):
    cfg = settings.current.mqtt
    if not mqtt_client.is_connected():
        # Telemetry goes out again on the next tick. Queueing it while offline
        # would only grow memory and send a burst of stale messages later.
        log.debug("Not connected, %s not published", publish_topic)
        return
    try:
        # Publish a message to the topic every 5 seconds
        mqtt_client.publish(cfg.client_id + "/" + publish_topic, publish_message, qos=cfg.qos, retain=cfg.retain)
        # print(f"Published message: {publish_message} to topic: {publish_topic}")
    except Exception as e:
        log.warning("Publishing to %s failed: %s", publish_topic, e)

# The saddle heater's commands: what they switch, on or off
HEATER_COMMANDS = {
    'heater_relay_on': (switch_heater_relay, True),
    'heater_relay_off': (switch_heater_relay, False),  # the FET goes off first
    'heater_fet_on': (switch_heater_fet, True),
    'heater_fet_off': (switch_heater_fet, False),
    'heater_on': (switch_heater_thermostat, True),
    'heater_off': (switch_heater_thermostat, False),
}

# Callback function for when a message is received
def on_message(client, userdata, msg):
    client_id = settings.current.mqtt.client_id
    subscribe_topics = [
        client_id + "/command"
    ]

    # do something to filter incoming messages and call the necessary functions
    # Decode the message payload
    message = msg.payload.decode()
    log.info("Received message: %s from topic: %s, with qos: %s", message, msg.topic, msg.qos)
    
    # Filter incoming messages based on the topic
    if msg.topic not in subscribe_topics:
        log.warning("Received message: %s from topic: %s, Unknown topic, message ignored.", message, msg.topic)
        post_message(client,'errors', f"Received message: {message} from topic: {msg.topic}, Unknown topic, message ignored.")
        return

    # Filter incoming messages based on the message and topic
    if msg.topic == client_id + "/command" and message == "disarm_alarm":
        disarm_alarm()
    elif msg.topic == client_id + "/command" and message == "arm_alarm":
        arm_alarm()
    elif msg.topic == client_id + "/command" and message in HEATER_COMMANDS:
        # A retained command comes back on every reconnect: after a restart it would switch the heater on again
        if msg.retain:
            log.warning("Received message: %s from topic: %s, retained, so ignored.", message, msg.topic)
            post_message(client,'errors', f"Received message: {message} from topic: {msg.topic}, retained, so ignored. Clear it on the broker.")
            return
        switch, on = HEATER_COMMANDS[message]
        try:
            found = switch(on)
        except heater.BikeBatteryOff as e:
            log.warning("Received message: %s from topic: %s, but %s", message, msg.topic, e)
            post_message(client,'errors', f"Received message: {message} from topic: {msg.topic}, but {e}")
            return
        if not found:
            log.warning("Received message: %s from topic: %s, but there's no saddle heater.", message, msg.topic)
            post_message(client,'errors', f"Received message: {message} from topic: {msg.topic}, but there's no saddle heater (its pins couldn't be claimed at start-up).")
            return
    # add more else if here
    else:
        log.warning("Received message: %s from topic: %s, Unknown command.", message, msg.topic)
        post_message(client,'errors', f"Received message: {message} from topic: {msg.topic}, Unknown command.")
        return

    # post the new states back immediately
    post_message(client,'telemetry/alarm_state', alarm.current.state)
    if heater.current is not None:
        post_message(client,'telemetry/heater', json.dumps(heater.current.state()))
    # clear the errors by posting empty string
    post_message(client,'errors', f"")
    return

def on_connect(client, userdata, flags, reason_code, properties):
    cfg = settings.current.mqtt
    if reason_code.is_failure:
        _connection.failed(ConnectionRefusedError("the broker refused: %s" % reason_code))
        return
    _connection.succeeded()
    log.info("Connected to the MQTT broker at %s:%s (%s session)",
             cfg.host, cfg.port, 'resumed' if flags.session_present else 'new')
    granted = getattr(properties, 'SessionExpiryInterval', None)  # only sent when the broker lowers it
    if granted is not None and granted < cfg.session_expiry_s:
        log.warning("The broker keeps the session for %s s, not %s s: commands sent while offline "
                    "are lost after that", granted, cfg.session_expiry_s)
    client.publish(_status_topic(), 'online', qos=1, retain=True)  # replaces the retained Last Will

    # Subscribe on every connect, in case the broker lost the session. QoS 1:
    # brokers only queue QoS 1 and 2 messages for a client that's offline.
    topic = cfg.client_id + "/command/#"
    result, _ = client.subscribe(topic, qos=1)
    if result != mqtt.MQTT_ERR_SUCCESS:
        log.error("Can't subscribe to %s: %s", topic, mqtt.error_string(result))

def on_connect_fail(client, userdata):
    # paho doesn't say why; it's usually no network, or the broker is down
    cfg = settings.current.mqtt
    _connection.failed(ConnectionError("can't reach %s:%s" % (cfg.host, cfg.port)))

def on_disconnect(client, userdata, disconnect_flags, reason_code, properties):
    if reason_code.is_failure:
        log.warning("Lost the connection to the MQTT broker (%s), reconnecting", reason_code)
    else:
        log.info("Disconnected from the MQTT broker")

def on_subscribe(client, userdata, mid, reason_code_list, properties):
    # Since we subscribed only for a single channel, reason_code_list contains
    # a single entry
    if reason_code_list[0].is_failure:
        log.error("Broker rejected your subscription: %s", reason_code_list[0])
    else:
        log.info("Broker granted the following QoS: %s", reason_code_list[0].value)

def on_unsubscribe(client, userdata, mid, reason_code_list, properties):
    # Be careful, the reason_code_list is only present in MQTTv5.
    # In MQTTv3 it will always be empty
    if len(reason_code_list) == 0 or not reason_code_list[0].is_failure:
        log.info("unsubscribe succeeded (if SUBACK is received in MQTTv3 it success)")
    else:
        log.error("Broker replied with failure: %s", reason_code_list[0])
    # client.disconnect()

import json
import logging

from pi_tracker import alarm, bike_power, button, heater, history
from pi_tracker.failure_log import FailureLog
from pi_tracker.net.modem import get_modem_stats_sync
from pi_tracker.net.mqtt import post_message
from pi_tracker.sensors import thermistor
from pi_tracker.tracking import gps

log = logging.getLogger(__name__)

# telemetry/power_management: each field, and the PiJuice call that reads it
POWER_MANAGEMENT = {
    'status': 'GetStatus',
    'charge_level': 'GetChargeLevel',
    'fault_status': 'GetFaultStatus',
    'button_events': 'GetButtonEvents',
    'battery_temperature': 'GetBatteryTemperature',
    'battery_voltage': 'GetBatteryVoltage',
    'battery_current': 'GetBatteryCurrent',
    'io_voltage': 'GetIoVoltage',
    'io_current': 'GetIoCurrent',
}

# What the history can keep (pi_tracker/history.py): a telemetry topic without telemetry/,
# slashes as dots, then the field
FIELDS = (
    ('alarm_state',)
    + tuple('power_management.' + key for key in POWER_MANAGEMENT)
    + tuple('modem.' + key for key in ('present', 'signal_quality', 'signal_recent', 'primary_port', 'power_state',
                                       'current_modes'))
    + tuple('heater.' + key for key in ('relay', 'fet', 'thermostat', 'paused'))
    + tuple('bike_battery.' + key for key in ('voltage_v', 'current_a', 'power_w', 'energy_wh', 'charge_ah',
                                              'temperature_c'))
    + tuple(f'thermistor.{channel}.{key}' for channel in thermistor.CHANNELS
            for key in ('temperature_c', 'voltage_v', 'resistance_ohm'))
    + tuple('gps.' + key for key in gps.FIELDS)
)

_history_failures = {}  # source -> FailureLog: one that keeps failing doesn't flood the log

def post_battery(mqtt_client, pijuice):
    publish_message = json.dumps(pijuice.status.GetChargeLevel())
    post_message(mqtt_client, 'battery/level', publish_message)
    return True

def post_modem(mqtt_client, modem):
    publish_message = json.dumps(get_modem_stats_sync(modem))
    post_message(mqtt_client, 'modem/stats', publish_message)
    return True

def post_bike_battery(mqtt_client, ina228, power):
    """The bike battery's voltage, current, power, energy and charge from the INA228, on its own timer.
    `power` (pi_tracker/bike_power.py) says which readings go out, and the saddle heater follows it."""
    reading = {name: round(value, 4) for name, value in ina228.read_data().items()}
    log.debug("INA228 %s", reading)
    change, post = power.update(reading['voltage_v'])
    if post:
        post_message(mqtt_client, 'telemetry/bike_battery', json.dumps(reading))
        history.record(history.fields_of('bike_battery', reading))
    if change is not None and heater.current is not None:
        if change:
            heater.current.resume()
        else:
            heater.current.pause()
        state = heater.current.state()
        post_message(mqtt_client, 'telemetry/heater', json.dumps(state))
        history.record(history.fields_of('heater', state))
    return True

def run_thermostat(mqtt_client, saddle_heater):
    """The saddle heater's thermostat, on a timer of its own. A problem goes out on errors."""
    problem = saddle_heater.tick()
    if problem:
        post_message(mqtt_client, 'errors', problem)
    return True

def telemetry(mqtt_client, modem_watcher, pijuice):
    """A telemetry round: the alarm, the heater, the modem and the PiJuice go out, and the history keeps what it
    wants of them (pi_tracker/history.py). Offline, only that is read."""
    keeper = history.current
    if keeper is not None and not mqtt_client.is_connected():
        names = _this_round(keeper.wanted())
        if names:
            history.record(read_fields(names, modem_watcher, pijuice))
        return True
    if keeper is not None:
        keeper.back_online(mqtt_client)  # an outage that just ended is older than this round, so first
    values = {}
    try:
        # The alarm and heater states first: they matter most, and a failed PiJuice read below mustn't hold them
        # back. The heater's only while the bike battery may be on: off, it can't heat, and its pause went out once.
        values['alarm_state'] = alarm.current.state
        post_message(mqtt_client, 'telemetry/alarm_state', alarm.current.state)
        if heater.current is not None and not bike_power.is_off():
            state = heater.current.state()
            post_message(mqtt_client, 'telemetry/heater', json.dumps(state))
            values.update(history.fields_of('heater', state))
        modem = get_modem_stats_sync(modem_watcher.modem)
        post_message(mqtt_client, 'telemetry/modem', json.dumps(modem))
        values.update(history.fields_of('modem', modem))
        power_management = get_power_management_stats_sync(pijuice)
        post_message(mqtt_client, 'telemetry/power_management', json.dumps(power_management))
        values.update(history.fields_of('power_management', power_management))
    finally:
        history.record(values)  # what went out, also when a read on the way failed
    return True

def _this_round(names):
    """Those of `names` that a telemetry round sends: the alarm state, the modem's and the PiJuice's, and the
    heater's while the bike battery may be on. The bike battery and the thermistors go out on their own."""
    sources = {'', 'modem', 'power_management'}
    if heater.current is not None and not bike_power.is_off():
        sources.add('heater')
    return [name for name in names if name.rpartition('.')[0] in sources]

def get_power_management_stats_sync(pijuice, keys=tuple(POWER_MANAGEMENT)):
    """The PiJuice's `keys` (all of telemetry/power_management by default): each its value, or its error."""
    replies = {key: getattr(pijuice.status, POWER_MANAGEMENT[key])() for key in keys}
    if any(reply.get('error') == 'NO_ERROR' for reply in replies.values()):
        button.pijuice_used()  # see pi_tracker/button.py: while armed it reads the PiJuice only if nothing else has
    return {key: check_if_power_management_error_exist(reply) for key, reply in replies.items()}

def read_fields(names, modem_watcher, pijuice):
    """This round's values of `names` (a telemetry round's FIELDS), each read once: None for what couldn't be
    read."""
    wanted = {}
    for name in names:
        source, _, key = name.rpartition('.')
        wanted.setdefault(source, []).append(key)
    values = {}
    for source, keys in wanted.items():
        failures = _history_failures.setdefault(source, FailureLog(f"Reading {source or 'alarm_state'} for the history", log))
        try:
            data = _read_source(source, keys, modem_watcher, pijuice)
        except Exception as e:
            failures.failed(e)
            data = None
        else:
            failures.succeeded()
        for key in keys:
            values[f'{source}.{key}' if source else key] = None if data is None else data.get(key)
    return {name: values[name] for name in names}

def _read_source(source, keys, modem_watcher, pijuice):
    if not source:
        return {'alarm_state': alarm.current.state}
    if source == 'power_management':
        return get_power_management_stats_sync(pijuice, keys)
    if source == 'modem':
        return get_modem_stats_sync(modem_watcher.modem)
    if source == 'heater' and heater.current is not None:
        return heater.current.state()
    return None

def check_if_power_management_error_exist(reply):
    if "error" not in reply:
        return reply

    if "data" not in reply:
        return reply
        
    if reply['error'] == "NO_ERROR":
        return reply['data']
    else:
        return reply['error']

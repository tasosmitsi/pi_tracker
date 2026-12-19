import json
import logging

from pi_tracker import alarm, bike_power, heater
from pi_tracker.net.modem import get_modem_stats_sync
from pi_tracker.net.mqtt import post_message

log = logging.getLogger(__name__)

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
    if change is not None and heater.current is not None:
        if change:
            heater.current.resume()
        else:
            heater.current.pause()
        post_message(mqtt_client, 'telemetry/heater', json.dumps(heater.current.state()))
    return True

def run_thermostat(mqtt_client, saddle_heater):
    """The saddle heater's thermostat, on a timer of its own. A problem goes out on errors."""
    problem = saddle_heater.tick()
    if problem:
        post_message(mqtt_client, 'errors', problem)
    return True

def telemetry(mqtt_client, modem_watcher, pijuice, history=None):
    # Offline, only the PiJuice's battery current is read, into `history` (pi_tracker/power_history.py)
    if history is not None and not mqtt_client.is_connected():
        history.record(check_if_power_management_error_exist(pijuice.status.GetBatteryCurrent()))
        return True
    if history:
        history.send(mqtt_client)  # older than this round, so first
    # The alarm and heater states first: they matter most, and a failed PiJuice read below mustn't hold them back.
    # The heater's only while the bike battery may be on: off, it can't heat, and its pause went out once.
    post_message(mqtt_client, 'telemetry/alarm_state', alarm.current.state)
    if heater.current is not None and not bike_power.is_off():
        post_message(mqtt_client, 'telemetry/heater', json.dumps(heater.current.state()))
    post_message(mqtt_client, 'telemetry/modem', json.dumps(get_modem_stats_sync(modem_watcher.modem)))
    post_message(mqtt_client, 'telemetry/power_management', json.dumps(get_power_management_stats_sync(pijuice)))
    return True

def get_power_management_stats_sync(pijuice):
    stats = {}
    stats['status'] = pijuice.status.GetStatus()
    stats['charge_level'] = pijuice.status.GetChargeLevel()
    stats['fault_status'] = pijuice.status.GetFaultStatus()
    stats['button_events'] = pijuice.status.GetButtonEvents()
    stats['battery_temperature'] = pijuice.status.GetBatteryTemperature()
    stats['battery_voltage'] = pijuice.status.GetBatteryVoltage()
    stats['battery_current'] = pijuice.status.GetBatteryCurrent()
    stats['io_voltage'] = pijuice.status.GetIoVoltage()
    stats['io_current'] = pijuice.status.GetIoCurrent()

    for key, value in stats.items():
        stats[key] = check_if_power_management_error_exist(value)

    return stats

def check_if_power_management_error_exist(reply):
    if "error" not in reply:
        return reply

    if "data" not in reply:
        return reply
        
    if reply['error'] == "NO_ERROR":
        return reply['data']
    else:
        return reply['error']

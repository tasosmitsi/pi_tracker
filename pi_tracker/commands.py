"""
Every command the tracker takes, in one place. A command comes in on
<client_id>/command as its name, then its arguments if it takes any, separated
by spaces. on_message (pi_tracker/net/mqtt.py) looks it up in COMMANDS and runs it.
"""
import dataclasses
from typing import Callable

from pi_tracker import heater, history
from pi_tracker.actions import arm_alarm, disarm_alarm, switch_heater_fet, switch_heater_relay, switch_heater_thermostat


class CommandError(Exception):
    """Why a command can't be carried out. Its text goes out on errors."""


@dataclasses.dataclass(frozen=True)
class Command:
    run: Callable          # run(mqtt_client, *arguments)
    arguments: str = ''    # what it takes, as in 'FROM [TO]'; one in brackets is optional
    retained: bool = True  # False: a retained copy is refused, as it would run again on every reconnect

    def check(self, args):
        """What's wrong with `args`, or None when they fit."""
        names = self.arguments.split()
        required = len([name for name in names if not name.startswith('[')])
        if required <= len(args) <= len(names):
            return None
        return f"takes {self.arguments}" if names else "takes no arguments"


def _alarm(action):
    return lambda mqtt_client: action()


def _heater(switch, on):
    def run(mqtt_client):
        try:
            found = switch(on)
        except heater.BikeBatteryOff as e:
            raise CommandError(str(e)) from e
        if not found:
            raise CommandError("there's no saddle heater (its pins couldn't be claimed at start-up).")
    return run


def _saved_outages():
    """The History, if it saves outages; only then do the history commands work."""
    if history.current is None or not history.current.saves:
        raise CommandError("no outages are saved: history.save is off in config.yml.")
    return history.current


def _time_range(start, end):
    try:
        return history.time_range(start, end)
    except ValueError as e:
        raise CommandError(str(e)) from e


def _saved(keeper, *time_range):
    try:
        return keeper.saved(*time_range)
    except OSError as e:
        raise CommandError(f"the saved outages can't be read: {e}") from e


def _send_history(mqtt_client, start, end=None):
    keeper = _saved_outages()
    first, last = _time_range(start, end)
    span = f"from {first.isoformat(timespec='seconds')} to {last.isoformat(timespec='seconds')}"
    outages = [outage for outage in _saved(keeper, first, last) if outage.readings]
    total = sum(outage.readings for outage in outages)
    if not total:
        raise CommandError(f"there are no saved readings {span}.")
    if total > keeper.max_send_readings:
        raise CommandError(f"there are {total} saved readings {span}, more than history.max_send_readings "
                           f"({keeper.max_send_readings}): ask for less.")
    sent, parts = keeper.send_saved(mqtt_client, outages, first, last)
    if sent < parts:
        raise CommandError(f"only {sent} of the {parts} parts went out; try again.")


def _list_history(mqtt_client, start=None, end=None):
    keeper = _saved_outages()
    outages = _saved(keeper, *_time_range(start, end)) if start is not None else _saved(keeper)
    rc = keeper.publish_list(mqtt_client, outages)
    if rc != history.MQTT_ERR_SUCCESS:
        raise CommandError(f"the list didn't go out ({rc}); try again.")


COMMANDS = {
    'arm_alarm': Command(_alarm(arm_alarm)),
    'disarm_alarm': Command(_alarm(disarm_alarm)),
    # A retained heater command would switch the heater again on every reconnect, also after a restart
    'heater_on': Command(_heater(switch_heater_thermostat, True), retained=False),
    'heater_off': Command(_heater(switch_heater_thermostat, False), retained=False),
    'heater_relay_on': Command(_heater(switch_heater_relay, True), retained=False),
    'heater_relay_off': Command(_heater(switch_heater_relay, False), retained=False),  # the FET goes off first
    'heater_fet_on': Command(_heater(switch_heater_fet, True), retained=False),
    'heater_fet_off': Command(_heater(switch_heater_fet, False), retained=False),
    # Saved outages (history.save). A retained copy would send them again on every reconnect
    'send_history': Command(_send_history, 'FROM [TO]', retained=False),
    'list_history': Command(_list_history, '[FROM] [TO]', retained=False),
}

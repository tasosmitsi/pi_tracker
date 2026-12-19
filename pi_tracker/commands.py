"""
Every command the tracker takes, in one place. A command comes in on
<client_id>/command as its name, then its arguments if it takes any, separated
by spaces. on_message (pi_tracker/net/mqtt.py) looks it up in COMMANDS and runs it.
"""
import dataclasses
from typing import Callable

from pi_tracker import heater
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
}

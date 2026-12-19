"""
The tracker's state: a few factors, each changing what it can do and how
often it reports. They're all defined here. The history saves the state at
the top of each file and on every change (pi_tracker/history.py).
"""
from pi_tracker import alarm, bike_power

mqtt_client = None  # main.py sets it; the link is its connection to the broker


def online():
    return mqtt_client is not None and mqtt_client.is_connected()


def _alarm():
    return 'unknown' if alarm.current is None else alarm.NAMES.get(alarm.current.state, str(alarm.current.state))


def _link():
    return 'online' if online() else 'offline'


def _bike_battery():
    on = None if bike_power.current is None else bike_power.current.on
    return 'unknown' if on is None else 'on' if on else 'off'


FACTORS = {
    'alarm': _alarm,                # disarmed, armed or panic
    'link': _link,                  # online or offline: connected to the broker or not
    'bike_battery': _bike_battery,  # on or off; unknown until its readings decide (pi_tracker/bike_power.py)
}


def now():
    """Each factor's value now."""
    return {name: value() for name, value in FACTORS.items()}

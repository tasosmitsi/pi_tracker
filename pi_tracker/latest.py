"""
The latest reading of each sensor that's read on a timer or thread of its own
(the bike battery, the thermistors), for the history to pick from. A reading
counts until it's older than the max age its sensor gave; then there's none.
"""
import time

_readings = {}  # name -> (time.monotonic() when it was put, values, max_age_s)


def put(name, values, max_age_s, clock=time.monotonic):
    _readings[name] = (clock(), values, max_age_s)


def get(name, clock=time.monotonic):
    """The values last put under `name`, or None if there are none or they're too old."""
    entry = _readings.get(name)
    if entry is None:
        return None
    when, values, max_age_s = entry
    return values if clock() - when <= max_age_s else None

"""
Whether the bike battery is on, from the INA228's voltage. While it's off,
nothing it powers can run: the saddle heater pauses, the thermistors aren't
read, and the battery's own reading goes out only every `post_while_off_s`.

Off below `off_below_v` and on from `on_from_v`; a voltage in between changes
nothing. The first reading that's on or off decides at once, so a heater_on
restored at start-up knows where it stands. After that, a change counts once
the readings have agreed for `settle_s`.
"""
import logging
import time

log = logging.getLogger(__name__)

current = None  # the BikePower, or None while there's none; main.py sets it


def is_off():
    """True once the readings have shown the bike battery off. While it's on or not known yet, False."""
    return current is not None and current.on is False


class BikePower:
    """The bike battery's state, from one reading after another, and which readings go out."""

    def __init__(self, off_below_v, on_from_v, settle_s, post_while_off_s, clock=time.monotonic):
        self.on = None             # True or False once the readings have decided it
        self._off_below_v = off_below_v
        self._on_from_v = on_from_v
        self._settle_s = settle_s
        self._post_while_off_s = post_while_off_s
        self._clock = clock
        self._pending = None       # (on, since): readings pointing the other way, and since when
        self._posted_at = None

    def update(self, voltage_v):
        """One reading. Returns (change, post): change is True or False when the battery has just gone
        on or off, else None. post says whether this reading goes out: while the battery is off, only the
        one that switched it off and then one every post_while_off_s."""
        now = self._clock()
        change = self._decide(voltage_v, now)
        if self.on is False and change is None and now - self._posted_at < self._post_while_off_s:
            return None, False
        self._posted_at = now
        return change, True

    def _decide(self, voltage_v, now):
        if voltage_v >= self._on_from_v:
            reading = True
        elif voltage_v < self._off_below_v:
            reading = False
        else:
            reading = None
        if reading is None or reading == self.on:
            self._pending = None
            return None
        if self._pending is None or self._pending[0] != reading:
            self._pending = (reading, now)
        if self.on is not None and now - self._pending[1] < self._settle_s:
            return None
        self._pending = None
        self.on = reading
        if reading:
            log.info("Bike battery on at %.1f V: the saddle heater and the thermistors carry on, unless the alarm "
                     "is armed", voltage_v)
        else:
            log.info("Bike battery off at %.1f V: the saddle heater pauses, the thermistors aren't read, "
                     "and the battery's reading goes out every %g s", voltage_v, self._post_while_off_s)
        return reading

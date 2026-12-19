"""
The PiJuice SW1 button: a single press arms the alarm.

The button can only arm, never disarm, so whoever has the bike in their hands
can't switch the alarm off. Disarming is done remotely over MQTT.

SW1 is read only while the alarm is disarmed: armed, a press does nothing. One
made then stays stored in the PiJuice, so a disarm drops it before the next
poll could arm the alarm with it.

A PiJuice that hasn't heard from the Pi over I²C for 15 s takes it for halted
and, on charger power, power-cycles it. So while armed the PiJuice is still
read whenever nothing else has for a while; telemetry usually has.

The PiJuice library can't take two transfers at once, so what uses it runs on
the GLib main loop. main.py sets `current`.
"""
import logging
import time

from pi_tracker import actions, alarm

log = logging.getLogger(__name__)

QUIET_MAX_S = 10  # the longest the PiJuice goes without a read while armed; its firmware acts at 15 s

current = None       # the Button while the PiJuice is open; main.py sets it
_drop_asked = False  # a disarm asked to drop a press made while armed


def drop_press():
    """A disarm, from any thread, before it changes the alarm: a press made while armed is dropped on the main
    loop, and in any case before the next poll reads SW1."""
    global _drop_asked
    _drop_asked = True
    if current is not None:
        current._schedule(current.drop_now)


def pijuice_used():
    """Something else read the PiJuice and it answered (telemetry, on the main loop)."""
    if current is not None:
        current.used()


class Button:
    """SW1, polled every poll_s by a GLib timer. `schedule(func)` has func run once on the main loop, before the
    timers that are due; GLib's idle_add by default."""

    def __init__(self, pijuice, poll_s, clock=time.monotonic, schedule=None):
        self._pijuice = pijuice
        self._poll_s = poll_s
        self._clock = clock
        self._schedule = schedule or _on_main_loop
        self._used_at = None     # self._clock() when the PiJuice last answered
        self._last_error = None  # the last error the PiJuice reported, so it is logged only once
        if poll_s > QUIET_MAX_S:
            log.warning("intervals.button_poll_s is %s s: while the alarm is armed the PiJuice may go that long "
                        "without a read, over %d s, and power-cycle the Pi", poll_s, QUIET_MAX_S)

    def check_button(self):
        """One poll. Runs from a GLib timer, so it must not block. Disarmed, a single press on SW1 arms the alarm.
        Armed, SW1 isn't read, and the PiJuice only if the next poll would come over QUIET_MAX_S after its last
        answer."""
        armed = alarm.armed()  # before the drop: a disarm asks for that first, then disarms
        if _drop_asked and not self._drop():
            return True        # SW1 couldn't be read: no poll until the drop is done
        if armed:
            if self._used_at is None or self._clock() - self._used_at + self._poll_s > QUIET_MAX_S:
                self._read('GetStatus')  # any read will do
            return True
        events = self._read('GetButtonEvents')
        if events is not None and events.get('SW1') == 'SINGLE_PRESS':
            log.info("SW1 pressed")
            actions.arm_alarm()
            self._pijuice.status.AcceptButtonEvent('SW1')
        # Other SW1 events are left alone: the PiJuice software uses long presses
        # to halt or power off the Pi.
        return True

    def used(self):
        """The PiJuice just answered."""
        self._used_at = self._clock()

    def drop_now(self):
        """drop_press() on the main loop. Returns False, so GLib runs it once."""
        if _drop_asked:
            try:
                self._drop()
            except Exception:
                log.exception("Can't drop a press made while armed; the next poll tries again")
        return False

    def _drop(self):
        """Accepts a single press made while armed, without arming. False when SW1 couldn't be read."""
        global _drop_asked
        _drop_asked = False  # before the read, so a disarm during it asks again
        events = None
        try:
            events = self._read('GetButtonEvents')
        finally:
            if events is None:
                _drop_asked = True  # not read: the next poll tries again
        if events is None:
            return False
        if events.get('SW1') == 'SINGLE_PRESS':
            self._pijuice.status.AcceptButtonEvent('SW1')
            log.info("SW1 was pressed while armed: dropped, so it doesn't arm the alarm again")
        return True

    def _read(self, name):
        """The PiJuice's status call `name`: its data, or None when it failed."""
        reply = getattr(self._pijuice.status, name)()
        error = reply.get('error')
        if error != 'NO_ERROR':
            if error != self._last_error:
                log.warning("Can't read the PiJuice: %s", error)
                self._last_error = error
            return None
        self.used()
        if self._last_error is not None:
            log.info("The PiJuice can be read again")
            self._last_error = None
        return reply.get('data', {})


def _on_main_loop(func):
    from gi.repository import GLib  # here, so the tests run without PyGObject
    GLib.idle_add(func, priority=GLib.PRIORITY_HIGH)

"""
The saddle heater: a relay on P1 of the Sense HAT (B) and a MOSFET on P0, each
fully on or off. Switched by hand with the heater_relay_* and heater_fet_*
commands, or by the thermostat: heater_on switches the relay on and lets tick()
switch the FET to hold the hottest thermistor at the setpoint, and heater_off
switches both off again.

Both are off from the start. The FET goes off before the relay opens, so the
relay never breaks the heater's current. main.py sets `current`; use
`heater.current`, as with alarm.current.
"""
import logging
import threading
import time

log = logging.getLogger(__name__)

FET_PIN = 17    # BCM; P0 on the Sense HAT (B), header pin 11
RELAY_PIN = 18  # BCM; P1, header pin 12. The relay is on while it's high (its board's jumpers on H)
STALE_S = 5     # thermistor readings older than this don't count

current = None  # the SaddleHeater, or None while there's none


class SaddleHeater:
    """The relay and the FET, as gpiozero output devices, and the thermostat. Thread-safe.

    The thermostat switches the FET off once the hottest thermistor reaches
    setpoint_c, and on again at hysteresis_c below it. Unless every thermistor
    has a fresh reading, it keeps the FET off. In any mode, a thermistor at
    cutoff_c switches both off.
    """

    def __init__(self, relay, fet, setpoint_c=45.0, hysteresis_c=1.0, cutoff_c=55.0, clock=time.monotonic):
        self._relay = relay
        self._fet = fet
        self._setpoint_c = setpoint_c
        self._hysteresis_c = hysteresis_c
        self._cutoff_c = cutoff_c
        self._clock = clock
        self._lock = threading.Lock()
        self._thermostat = False
        self._closed = False
        self._readings = {}      # the newest: channel -> °C, or None when open or shorted
        self._read_at = None     # self._clock() when they came
        self._problem = None     # the last one reported, so each is reported once

    @classmethod
    def open(cls, pin_factory=None, **thermostat):
        """Claims both pins, both off. `thermostat`: setpoint_c, hysteresis_c and cutoff_c."""
        # Imported here: mqtt.py imports this module, and its tests run without gpiozero
        from gpiozero import DigitalOutputDevice
        relay = DigitalOutputDevice(RELAY_PIN, initial_value=False, pin_factory=pin_factory)
        try:
            return cls(relay, DigitalOutputDevice(FET_PIN, initial_value=False, pin_factory=pin_factory), **thermostat)
        except Exception:
            relay.close()
            raise

    def switch_relay(self, on):
        """By hand: ends the thermostat. Off switches the FET off first."""
        with self._lock:
            self._end_thermostat()
            if on:
                self._relay.on()
            else:
                self._off()

    def switch_fet(self, on):
        """By hand: ends the thermostat."""
        with self._lock:
            self._end_thermostat()
            if on:
                self._fet.on()
            else:
                self._fet.off()

    def thermostat_on(self):
        """heater_on: the relay on, and tick() switches the FET from then on."""
        with self._lock:
            self._problem = None
            self._relay.on()
            self._thermostat = True

    def thermostat_off(self):
        """heater_off: the thermostat ends, and the FET goes off, then the relay."""
        with self._lock:
            self._problem = None
            self._thermostat = False
            self._off()

    def update_readings(self, readings):
        """The sensor loop's newest thermistor readings: channel -> °C, or None when open or shorted."""
        with self._lock:
            self._readings = dict(readings)
            self._read_at = self._clock()

    def tick(self):
        """One thermostat step, on a timer. Returns a problem to report, each one once, or None."""
        with self._lock:
            if self._closed:
                return None
            fresh = self._read_at is not None and self._clock() - self._read_at <= STALE_S
            readings = self._readings if fresh else {}
            valid = {channel: c for channel, c in readings.items() if c is not None}
            hottest = max(valid, key=valid.get) if valid else None
            if hottest is not None and valid[hottest] >= self._cutoff_c and (
                    self._thermostat or self._relay.value or self._fet.value):
                self._thermostat = False
                self._off()
                return self._report('cut-off', "Saddle heater cut off: %s at %.1f °C, over %g °C. Relay and FET off"
                                    % (hottest, valid[hottest], self._cutoff_c))
            if not self._thermostat:
                return None
            if not readings:
                self._fet.off()
                return self._report('stale', "Saddle heater: no thermistor readings for %d s. FET off until they're back"
                                    % STALE_S)
            broken = sorted(set(readings) - set(valid))
            if broken:
                self._fet.off()
                return self._report('broken ' + ' '.join(broken), "Saddle heater: %s open or shorted. FET off until it reads again"
                                    % ', '.join(broken))
            if self._problem is not None:
                log.info("Saddle heater: the thermistors read again, the thermostat carries on")
                self._problem = None
            if valid[hottest] >= self._setpoint_c:
                if self._fet.value:
                    self._fet.off()
                    log.info("Thermostat: FET off, %s at %.1f °C", hottest, valid[hottest])
            elif valid[hottest] <= self._setpoint_c - self._hysteresis_c:
                if not self._fet.value:
                    self._fet.on()
                    log.info("Thermostat: FET on, %s at %.1f °C", hottest, valid[hottest])
            return None

    def state(self):
        """{'relay': 0 or 1, 'fet': 0 or 1, 'thermostat': 0 or 1}. The relay and FET are read back from the pins."""
        with self._lock:
            return {'relay': self._relay.value, 'fet': self._fet.value, 'thermostat': int(self._thermostat)}

    def close(self):
        """Both off, then the pins are let go. Commands fail from then on, and tick() does nothing."""
        with self._lock:
            self._thermostat = False
            self._closed = True
            try:
                self._off()
            finally:
                self._fet.close()
                self._relay.close()

    def _end_thermostat(self):
        # A command by hand takes over: the FET goes off, in case the thermostat had it on
        if self._thermostat:
            self._thermostat = False
            self._fet.off()
            log.info("Thermostat off: the heater is switched by hand")
        self._problem = None

    def _report(self, key, message):
        if key == self._problem:
            return None
        self._problem = key
        log.warning("%s", message)
        return message

    def _off(self):
        try:
            self._fet.off()
        finally:
            self._relay.off()  # also when the FET didn't answer

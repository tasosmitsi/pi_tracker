"""
The saddle heater, switched by MQTT commands: a relay on P1 of the Sense HAT (B)
and a MOSFET on P0, each fully on or off. No temperature control yet.

Both are off from the start. The FET goes off before the relay opens, so the
relay never breaks the heater's current. main.py sets `current`; use
`heater.current`, as with alarm.current.
"""
import threading

FET_PIN = 17    # BCM; P0 on the Sense HAT (B), header pin 11
RELAY_PIN = 18  # BCM; P1, header pin 12. The relay is on while it's high (its board's jumpers on H)

current = None  # the SaddleHeater, or None while there's none


class SaddleHeater:
    """The relay and the FET, as gpiozero output devices. Thread-safe."""

    def __init__(self, relay, fet):
        self._relay = relay
        self._fet = fet
        self._lock = threading.Lock()

    @classmethod
    def open(cls, pin_factory=None):
        """Claims both pins, both off."""
        # Imported here: mqtt.py imports this module, and its tests run without gpiozero
        from gpiozero import DigitalOutputDevice
        relay = DigitalOutputDevice(RELAY_PIN, initial_value=False, pin_factory=pin_factory)
        try:
            return cls(relay, DigitalOutputDevice(FET_PIN, initial_value=False, pin_factory=pin_factory))
        except Exception:
            relay.close()
            raise

    def switch_relay(self, on):
        """Off switches the FET off first."""
        with self._lock:
            if on:
                self._relay.on()
            else:
                self._off()

    def switch_fet(self, on):
        with self._lock:
            if on:
                self._fet.on()
            else:
                self._fet.off()

    def state(self):
        """{'relay': 0 or 1, 'fet': 0 or 1}, read back from the pins."""
        with self._lock:
            return {'relay': self._relay.value, 'fet': self._fet.value}

    def close(self):
        """Both off, then the pins are let go. Commands fail from then on."""
        with self._lock:
            try:
                self._off()
            finally:
                self._fet.close()
                self._relay.close()

    def _off(self):
        try:
            self._fet.off()
        finally:
            self._relay.off()  # also when the FET didn't answer

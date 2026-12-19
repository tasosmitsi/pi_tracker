import importlib.util
import unittest

from pi_tracker import heater

# SaddleHeater.open() makes gpiozero devices; the rest is tested with fakes.
HAVE_GPIOZERO = importlib.util.find_spec('gpiozero') is not None


class FakeOutput:
    """Like a gpiozero DigitalOutputDevice. Adds what's done to it to `calls`, shared by both."""

    def __init__(self, name, calls, fails=False):
        self.name = name
        self.calls = calls
        self.fails = fails  # switching raises, like an lgpio error
        self.value = 0

    def on(self):
        self._switch(1)

    def off(self):
        self._switch(0)

    def close(self):
        self.calls.append(self.name + ' close')

    def _switch(self, value):
        self.calls.append('%s %s' % (self.name, 'on' if value else 'off'))
        if self.fails:
            raise OSError(5, 'Input/output error')
        self.value = value


class SwitchingTest(unittest.TestCase):
    def setUp(self):
        self.calls = []
        self.relay = FakeOutput('relay', self.calls)
        self.fet = FakeOutput('fet', self.calls)
        self.heater = heater.SaddleHeater(self.relay, self.fet)

    def test_each_switches_on_its_own(self):
        self.heater.switch_relay(True)
        self.assertEqual(self.heater.state(), {'relay': 1, 'fet': 0})
        self.heater.switch_fet(True)
        self.assertEqual(self.heater.state(), {'relay': 1, 'fet': 1})
        self.heater.switch_fet(False)
        self.assertEqual(self.heater.state(), {'relay': 1, 'fet': 0})

    def test_relay_off_switches_the_fet_off_first(self):
        # So the relay never breaks the heater's current
        self.heater.switch_relay(True)
        self.heater.switch_fet(True)
        del self.calls[:]
        self.heater.switch_relay(False)
        self.assertEqual(self.calls, ['fet off', 'relay off'])
        self.assertEqual(self.heater.state(), {'relay': 0, 'fet': 0})

    def test_the_relay_goes_off_even_when_the_fet_fails(self):
        self.heater.switch_relay(True)
        self.fet.fails = True
        with self.assertRaises(OSError):
            self.heater.switch_relay(False)
        self.assertEqual(self.relay.value, 0)

    def test_closing_switches_both_off_then_lets_the_pins_go(self):
        self.heater.switch_relay(True)
        self.heater.switch_fet(True)
        del self.calls[:]
        self.heater.close()
        self.assertEqual(self.calls, ['fet off', 'relay off', 'fet close', 'relay close'])

    def test_the_pins_are_let_go_even_when_switching_off_fails(self):
        self.heater.switch_relay(True)
        self.fet.fails = True
        with self.assertRaises(OSError):
            self.heater.close()
        self.assertEqual(self.relay.value, 0)
        self.assertEqual(self.calls[-2:], ['fet close', 'relay close'])


@unittest.skipUnless(HAVE_GPIOZERO, 'gpiozero is not installed')
class PinsTest(unittest.TestCase):
    def setUp(self):
        from gpiozero.pins.mock import MockFactory
        self.factory = MockFactory()
        self.relay_pin = self.factory.pin(heater.RELAY_PIN)
        self.fet_pin = self.factory.pin(heater.FET_PIN)

    def test_both_start_off_and_the_relay_is_on_while_its_pin_is_low(self):
        saddle = heater.SaddleHeater.open(pin_factory=self.factory)
        self.assertEqual((self.relay_pin.function, self.fet_pin.function), ('output', 'output'))
        self.assertEqual((self.relay_pin.state, self.fet_pin.state), (1, 0))
        self.assertEqual(saddle.state(), {'relay': 0, 'fet': 0})

        saddle.switch_relay(True)
        saddle.switch_fet(True)
        self.assertEqual((self.relay_pin.state, self.fet_pin.state), (0, 1))
        self.assertEqual(saddle.state(), {'relay': 1, 'fet': 1})
        saddle.close()

    def test_closed_it_drives_nothing_and_takes_no_commands(self):
        from gpiozero import GPIODeviceClosed
        saddle = heater.SaddleHeater.open(pin_factory=self.factory)
        saddle.switch_relay(True)
        saddle.switch_fet(True)
        saddle.close()
        self.assertEqual((self.relay_pin.state, self.fet_pin.state), (1, 0))  # the last levels: off
        self.assertEqual((self.relay_pin.function, self.fet_pin.function), ('input', 'input'))
        with self.assertRaises(GPIODeviceClosed):
            saddle.switch_fet(True)

    def test_when_the_fet_pin_is_taken_the_relay_pin_is_let_go(self):
        from gpiozero import DigitalOutputDevice, GPIOPinInUse
        taken = DigitalOutputDevice(heater.FET_PIN, pin_factory=self.factory)
        with self.assertRaises(GPIOPinInUse):
            heater.SaddleHeater.open(pin_factory=self.factory)
        DigitalOutputDevice(heater.RELAY_PIN, pin_factory=self.factory).close()  # free again
        taken.close()


if __name__ == '__main__':
    unittest.main()

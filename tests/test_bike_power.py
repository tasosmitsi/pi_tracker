import unittest

from pi_tracker import bike_power


class FakeClock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class BikePowerTest(unittest.TestCase):
    def setUp(self):
        self.clock = FakeClock()
        self.power = bike_power.BikePower(off_below_v=20, on_from_v=40, settle_s=3, post_while_off_s=300,
                                          clock=self.clock)

    def read(self, voltage_v, after_s=1):
        """One reading, after_s after the last one, as the timer gives them."""
        self.clock.now += after_s
        return self.power.update(voltage_v)

    def switch(self, voltage_v):
        """Readings a second apart until the state follows them."""
        for _ in range(4):
            change, post = self.read(voltage_v)
            if change is not None:
                return
        self.fail("%s V didn't switch it" % voltage_v)

    def test_the_first_clear_reading_decides_at_once(self):
        with self.assertLogs('pi_tracker.bike_power', 'INFO') as logs:
            self.assertEqual(self.read(52.4), (True, True))
        self.assertIn('Bike battery on at 52.4 V', logs.output[0])
        self.assertTrue(self.power.on)

    def test_a_first_reading_in_between_decides_nothing(self):
        self.assertEqual(self.read(30.0), (None, True))
        self.assertIsNone(self.power.on)

    def test_after_the_first_reading_a_change_waits_settle_s(self):
        # Off at start-up, then the bike battery is switched on
        with self.assertLogs('pi_tracker.bike_power', 'INFO'):
            self.assertEqual(self.read(0.0), (False, True))
        for _ in range(3):
            self.assertEqual(self.read(52.4), (None, False))
        with self.assertLogs('pi_tracker.bike_power', 'INFO'):
            self.assertEqual(self.read(52.4), (True, True))

    def test_off_once_under_off_below_v_for_settle_s(self):
        self.switch(52.0)
        for _ in range(3):
            self.assertEqual(self.read(0.0), (None, True))  # still on, so still posted
        with self.assertLogs('pi_tracker.bike_power', 'INFO') as logs:
            self.assertEqual(self.read(0.0), (False, True))
        self.assertIn('Bike battery off at 0.0 V', logs.output[0])
        self.assertIs(self.power.on, False)

    def test_while_off_one_reading_goes_out_every_post_while_off_s(self):
        self.switch(52.0)
        self.switch(0.0)
        self.assertEqual(self.read(0.0, after_s=299), (None, False))
        self.assertEqual(self.read(0.0, after_s=1), (None, True))
        self.assertEqual(self.read(0.0), (None, False))

    def test_back_on_every_reading_goes_out_again(self):
        self.switch(52.0)
        self.switch(0.0)
        for _ in range(3):
            self.assertEqual(self.read(53.1), (None, False))
        self.assertEqual(self.read(53.1), (True, True))
        self.assertEqual(self.read(53.1), (None, True))

    def test_a_short_dip_changes_nothing(self):
        self.switch(52.0)
        self.read(0.0)
        self.read(0.0)
        self.read(52.0)  # starts the wait again
        for _ in range(3):
            self.assertEqual(self.read(0.0), (None, True))
        self.assertTrue(self.power.on)
        self.assertEqual(self.read(0.0), (False, True))

    def test_a_voltage_in_between_changes_nothing(self):
        self.switch(52.0)
        for _ in range(10):
            self.assertEqual(self.read(30.0), (None, True))
        self.assertTrue(self.power.on)
        self.switch(0.0)
        for _ in range(10):
            self.assertEqual(self.read(30.0), (None, False))
        self.assertIs(self.power.on, False)

    def test_a_sagging_battery_stays_on(self):
        self.switch(52.0)
        for _ in range(10):
            self.read(36.5)  # under load, near empty
        self.assertTrue(self.power.on)

    def test_without_settle_s_one_reading_switches(self):
        power = bike_power.BikePower(off_below_v=20, on_from_v=40, settle_s=0, post_while_off_s=300, clock=self.clock)
        with self.assertLogs('pi_tracker.bike_power', 'INFO'):
            self.assertEqual(power.update(0.0), (False, True))


class IsOffTest(unittest.TestCase):
    def setUp(self):
        self.saved = bike_power.current

    def tearDown(self):
        bike_power.current = self.saved

    def test_only_off_once_the_readings_say_so(self):
        bike_power.current = None
        self.assertFalse(bike_power.is_off())
        bike_power.current = bike_power.BikePower(off_below_v=20, on_from_v=40, settle_s=0, post_while_off_s=300)
        self.assertFalse(bike_power.is_off())  # not known yet
        with self.assertLogs('pi_tracker.bike_power', 'INFO'):
            bike_power.current.update(0.0)
        self.assertTrue(bike_power.is_off())
        with self.assertLogs('pi_tracker.bike_power', 'INFO'):
            bike_power.current.update(52.0)
        self.assertFalse(bike_power.is_off())


if __name__ == '__main__':
    unittest.main()

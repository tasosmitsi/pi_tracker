import unittest

from pi_tracker import latest


class LatestTest(unittest.TestCase):
    def setUp(self):
        latest._readings.clear()
        self.addCleanup(latest._readings.clear)
        self.now = 100.0

    def clock(self):
        return self.now

    def test_a_reading_counts_until_it_is_older_than_its_max_age(self):
        latest.put('bike_battery', {'voltage_v': 52.1}, max_age_s=5, clock=self.clock)
        self.now = 105.0
        self.assertEqual(latest.get('bike_battery', clock=self.clock), {'voltage_v': 52.1})
        self.now = 105.1
        self.assertIsNone(latest.get('bike_battery', clock=self.clock))

    def test_a_newer_reading_replaces_the_old_one(self):
        latest.put('bike_battery', {'voltage_v': 52.1}, max_age_s=5, clock=self.clock)
        latest.put('bike_battery', None, max_age_s=5, clock=self.clock)  # say, an open thermistor
        self.assertIsNone(latest.get('bike_battery', clock=self.clock))

    def test_nothing_put_is_none(self):
        self.assertIsNone(latest.get('thermistor.AIN0'))

import functools
import operator
import unittest

from pi_tracker.tracking import nmea


def sentence(body):
    """`body` as an NMEA sentence, with its checksum."""
    return '$%s*%02X' % (body, functools.reduce(operator.xor, map(ord, body), 0))


# The modem's own sentences before its first fix (2026-12-19), as ModemManager handed them over
NO_FIX = [
    '$GPGSA,A,1,,,,,,,,,,,,,,,,*32',
    '$GNGNS,,,,,,NNN,,,,,,*1D',
    '$GPRMC,,V,,,,,,,,,,N*53',
    '$PQXFI,,,,,,,,,,*56',
    '$GNGSA,A,1,,,,,,,,,,,,,,,,*2C',
    '$BDGSA,A,1,,,,,,,,,,,,,,,*0F',
    '$GPGSV,1,1,01,50,,,34,1*67',
    '$BDGSV,1,1,03,02,,,44,03,,,47,05,,,33,0,4*68',
    '$GPGGA,,,,,,0,,,,,,,,*66',
    '$GPVTG,,T,,M,,N,,K,N*2C',
]

# A made-up fix laid out like the modem's, at NMEA's usual example position. ModemManager hands a GSV
# sequence over as one trace
FIX = [
    sentence('GPGGA,123519.00,4807.038000,N,01131.000000,E,1,08,0.9,545.4,M,46.9,M,,'),
    sentence('GPRMC,123519.00,A,4807.038000,N,01131.000000,E,22.4,84.4,230394,1.8,W,A'),
    sentence('GPGSA,A,3,04,05,09,12,24,25,29,31,,,,,1.6,0.9,1.3'),
    sentence('GNGSA,A,3,,,,,,,,,,,,,1.6,0.9,1.3,2'),
    sentence('BDGSA,A,1,,,,,,,,,,,,,,,'),
    sentence('PQXFI,123519.0,4807.038000,N,01131.000000,E,545.4,4.2,7.5,0.3'),
    sentence('GPGSV,2,1,05,04,62,284,44,05,53,068,41,09,18,123,,12,31,201,35,1') + '\r\n'
    + sentence('GPGSV,2,2,05,24,47,233,40,1'),
    sentence('GLGSV,1,1,01,79,55,313,38,1'),
]

NOTHING = {'fix': False, 'time': None, 'latitude': None, 'longitude': None, 'altitude_m': None, 'speed_kmh': None,
           'course_deg': None, 'fix_type': None, 'satellites_used': None, 'hdop': None, 'pdop': None, 'vdop': None,
           'error_h_m': None, 'error_v_m': None, 'in_view': {}}


class FieldsTest(unittest.TestCase):
    def test_the_modems_sentences_pass_their_checksums(self):
        for line in NO_FIX:
            self.assertIsNotNone(nmea.fields(line), line)
        self.assertEqual(nmea.fields('$GPGSV,1,1,01,50,,,34,1*67'), ['GPGSV', '1', '1', '01', '50', '', '', '34', '1'])

    def test_a_wrong_or_missing_checksum_is_refused(self):
        self.assertIsNone(nmea.fields('$GPGGA,,,,,,0,,,,,,,,*67'))
        self.assertIsNone(nmea.fields('$GPGGA,,,,,,0,,,,,,,,'))
        self.assertIsNone(nmea.fields('GPGGA,,,,,,0,,,,,,,,*66'))
        self.assertIsNone(nmea.fields(''))


class SummaryTest(unittest.TestCase):
    def test_before_the_first_fix(self):
        self.assertEqual(nmea.summary(NO_FIX), {**NOTHING, 'fix_type': 1, 'in_view': {
            'gps': [[50, None, None, 34]],
            'beidou': [[2, None, None, 44], [3, None, None, 47], [5, None, None, 33]]}})

    def test_a_fix(self):
        self.assertEqual(nmea.summary(FIX), {
            'fix': True, 'time': '1994-03-23T12:35:19Z', 'latitude': 48.1173, 'longitude': 11.516667,
            'altitude_m': 545.4, 'speed_kmh': 41.5, 'course_deg': 84.4, 'fix_type': 3, 'satellites_used': 8,
            'hdop': 0.9, 'pdop': 1.6, 'vdop': 1.3, 'error_h_m': 4.2, 'error_v_m': 7.5,
            'in_view': {'gps': [[4, 62, 284, 44], [5, 53, 68, 41], [9, 18, 123, None], [12, 31, 201, 35],
                                [24, 47, 233, 40]],
                        'glonass': [[79, 55, 313, 38]]}})

    def test_south_and_west_are_negative(self):
        found = nmea.summary([sentence('GPGGA,123519.00,3352.500000,S,07037.800000,W,1,05,1.2,10.0,M,,M,,')])
        self.assertEqual((found['latitude'], found['longitude']), (-33.875, -70.63))

    def test_the_combined_sentence_wins(self):
        found = nmea.summary([sentence('GPGGA,123519.00,4807.038000,N,01131.000000,E,1,04,2.0,500.0,M,,M,,'),
                              sentence('GNGGA,123519.00,4807.038000,N,01131.000000,E,1,09,0.8,545.4,M,,M,,')])
        self.assertEqual((found['satellites_used'], found['hdop'], found['altitude_m']), (9, 0.8, 545.4))

    def test_without_rmc_gga_says_whether_it_is_a_fix(self):
        self.assertTrue(nmea.summary([sentence('GPGGA,123519.00,4807.038000,N,01131.000000,E,1,04,2.0,,M,,M,,')])['fix'])
        self.assertFalse(nmea.summary(['$GPGGA,,,,,,0,,,,,,,,*66'])['fix'])

    def test_rmc_alone_gives_the_position(self):
        found = nmea.summary([sentence('GPRMC,123519.00,A,4807.038000,N,01131.000000,E,0.0,,230394,,,A')])
        self.assertEqual((found['fix'], found['latitude'], found['longitude'], found['altitude_m'], found['speed_kmh']),
                         (True, 48.1173, 11.516667, None, 0.0))

    def test_short_or_odd_sentences_are_left_out(self):
        self.assertEqual(nmea.summary([sentence('GPGGA'), sentence('GP'), sentence('GPGSV,1,1,01,04'), 'junk',
                                       sentence('GPRMC,99,A,,,,,,,321399,,,A')]),
                         {**NOTHING, 'fix': True, 'in_view': {'gps': []}})


if __name__ == '__main__':
    unittest.main()

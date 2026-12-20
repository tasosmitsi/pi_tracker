"""map/index.html against what the tracker sends."""
import pathlib
import re
import unittest

from pi_tracker import settings
from pi_tracker.tracking import gps
from tests.test_nmea import FIX

REPO = pathlib.Path(__file__).resolve().parent.parent


class MapPageTest(unittest.TestCase):
    def setUp(self):
        self.page = (REPO / 'map' / 'index.html').read_text(encoding='utf-8')

    def test_it_reads_only_fields_the_tracker_sends(self):
        sent = gps.Gps(None, None).message(FIX)
        read = set(re.findall(r'\bgps\.([a-z_]+)', self.page))
        self.assertGreater(len(read), 10)
        self.assertEqual(read - set(sent), set())

    def test_by_default_it_connects_where_the_tracker_does(self):
        mqtt = settings.load(str(REPO / 'config.yml')).mqtt
        broker = re.search(r"params\.get\('broker'\) \|\| '([^']+)'", self.page).group(1)
        prefix = re.search(r"params\.get\('prefix'\) \|\| '([^']+)'", self.page).group(1)
        self.assertEqual((broker, prefix), (f'wss://{mqtt.host}:{mqtt.port}{mqtt.path}', mqtt.client_id))

    def test_every_file_from_elsewhere_is_pinned(self):
        tags = re.findall(r'<(?:script|link)\b[^>]*\b(?:src|href)="https?://[^>]*>', self.page)
        self.assertEqual(len(tags), 3)
        for tag in tags:
            with self.subTest(tag=tag):
                self.assertRegex(tag, r'@\d+\.\d+\.\d+/')
                self.assertRegex(tag, r'integrity="sha(256|384|512)-[A-Za-z0-9+/]+={0,2}"')
                self.assertIn('crossorigin="anonymous"', tag)

    def test_message_text_goes_in_as_text_only(self):
        self.assertNotIn('innerHTML', self.page)
        self.assertNotIn('insertAdjacentHTML', self.page)
        self.assertNotIn('bindPopup', self.page)

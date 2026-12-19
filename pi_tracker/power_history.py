"""
While the tracker is offline, each telemetry round keeps the PiJuice's battery
current here, with its time. Only in memory: a restart while offline loses it.
Back online, all of it goes out in one retained message on
history/power_management, oldest first, before that round's telemetry.
"""
import collections
import datetime
import json
import logging

from pi_tracker import settings

log = logging.getLogger(__name__)

TOPIC = 'history/power_management'
MAX_READINGS = 2000   # over a day at a 50 s telemetry interval, about 120 KB; past that the oldest go
MQTT_ERR_SUCCESS = 0  # paho's code for a message it has taken


class PowerHistory:
    def __init__(self, max_readings=MAX_READINGS, now=None):
        self._readings = collections.deque(maxlen=max_readings)
        self._now = now or (lambda: datetime.datetime.now(datetime.timezone.utc))
        self._full = False  # True once the warning that the oldest go has been logged

    def __len__(self):
        return len(self._readings)

    def record(self, battery_current):
        """Keeps one reading with the time now: mA as the PiJuice gives it, or its error."""
        if not self._readings:
            log.info("Offline: the battery current is kept for %s until the tracker is back", TOPIC)
        elif len(self._readings) == self._readings.maxlen and not self._full:
            log.warning("%d battery current readings kept while offline: from now on the oldest go",
                        len(self._readings))
            self._full = True
        self._readings.append({'time': self._now().isoformat(timespec='seconds'),
                               'battery_current': battery_current})

    def send(self, mqtt_client):
        """Publishes all the readings in one message. Returns how many went: 0 when paho refused it."""
        if not self._readings:
            return 0
        cfg = settings.current.mqtt
        readings = list(self._readings)
        try:
            # Retained: a subscriber that connects later still gets it, until the next outage's history replaces it
            rc = mqtt_client.publish(cfg.client_id + '/' + TOPIC, json.dumps(readings), qos=cfg.qos, retain=True).rc
        except Exception as e:
            rc = e
        if rc != MQTT_ERR_SUCCESS:
            log.warning("Publishing the %d readings kept while offline failed (%s); the next round tries again",
                        len(readings), rc)
            return 0
        self._readings.clear()
        self._full = False
        log.info("Sent %d battery current readings kept while offline", len(readings))
        return len(readings)

"""
The modem's GNSS, through ModemManager: switched on at start-up and kept on
while wanted, read every intervals.gps_s and published on telemetry/gps, fix
or not. README.md, GPS, has the message.
"""
import datetime
import json
import logging
import time

from pi_tracker import history
from pi_tracker.failure_log import FailureLog
from pi_tracker.tracking import nmea

log = logging.getLogger(__name__)

# ModemManager's location sources (MMModemLocationSource)
GPS_RAW = 1 << 1
GPS_NMEA = 1 << 2

# What the history can keep of telemetry/gps (pi_tracker/history.py): all but cell and in_view
FIELDS = ('fix', 'time', 'age_s', 'latitude', 'longitude', 'altitude_m', 'speed_kmh', 'course_deg', 'fix_type',
          'satellites_used', 'hdop', 'pdop', 'vdop', 'error_h_m', 'error_v_m', 'on_s')

current = None  # the Gps; main.py sets it, the gps_on and gps_off commands use it


class Gps:
    """Keeps the GNSS on while `on`, also after a modem reset or a switch-off by hand, and publishes what it
    sees. Its D-Bus calls don't wait for ModemManager, so the main loop runs on meanwhile."""

    def __init__(self, publish, modem_watcher, on=True, clock=time.monotonic, now=None):
        self.on = on
        self._publish = publish  # publish(topic, message)
        self._watcher = modem_watcher
        self._clock = clock
        self._now = now or (lambda: datetime.datetime.now(datetime.timezone.utc))
        self._calls = 0          # D-Bus calls under way
        self._on_since = None    # clock() when the tracker last switched the GNSS on
        self._first_fix = False  # since then
        self._failures = FailureLog('GPS', log)
        self._last_error = None

    def tick(self):
        """Switches the GNSS on if it should be on and isn't; reads it if it's on. On a GLib timer."""
        location = self._watcher.location
        if location is None or self._calls:
            return True
        try:
            enabled = int(location.get_enabled())
            if enabled & GPS_NMEA:
                location.get_full(None, self._read_done)
                self._calls += 1
            elif self.on:
                self._setup(location, enabled | GPS_NMEA)
        except Exception as e:
            self._failed("reading the modem", e)
        return True

    def switch(self, on):
        """gps_on and gps_off, until the next restart. False while there's no modem."""
        self.on = on
        self._last_error = None  # the command's reply clears errors: a failure now goes out again
        location = self._watcher.location
        if location is None:
            return False
        enabled = int(location.get_enabled())
        wanted = enabled | GPS_NMEA if on else enabled & ~(GPS_RAW | GPS_NMEA)  # GNSS stops when both are off
        if wanted != enabled:
            self._setup(location, wanted)
        return True

    def message(self, traces, cell=None):
        """telemetry/gps from NMEA `traces` and the 3GPP location `cell`."""
        found = nmea.summary(traces)
        age = None
        if found['time'] is not None:
            when = datetime.datetime.strptime(found['time'], '%Y-%m-%dT%H:%M:%SZ').replace(tzinfo=datetime.timezone.utc)
            age = round((self._now() - when).total_seconds(), 1)
        message = {'fix': found.pop('fix'), 'time': found.pop('time'), 'age_s': age}
        in_view = found.pop('in_view')
        message.update(found)
        message['on_s'] = None if self._on_since is None else round(self._clock() - self._on_since)
        message['cell'] = _cell(cell)
        message['in_view'] = in_view
        return message

    def _setup(self, location, sources):
        """Sets the enabled sources to `sources`; ModemManager wants all of them, the others go off."""
        on = bool(sources & GPS_NMEA)

        def done(source, result, *_):
            self._calls -= 1
            try:
                source.setup_finish(result)
            except Exception as e:
                self._failed("switching the GNSS %s" % ('on' if on else 'off'), e)
                return
            self._succeeded()
            self._on_since, self._first_fix = (self._clock() if on else None), False
            log.info("GNSS switched %s", 'on' if on else 'off')

        flags = type(location.get_enabled())  # PyGObject takes ModemManager's flags type, not a plain int
        location.setup(flags(sources), location.signals_location(), None, done)
        self._calls += 1

    def _read_done(self, source, result, *_):
        self._calls -= 1
        try:
            _, cell, gnss, _, _ = source.get_full_finish(result)
            traces = gnss.get_traces() if gnss is not None else None
            if not traces:
                return  # just switched on: nothing yet
            message = self.message(traces, cell)
        except Exception as e:
            self._failed("reading the GNSS", e)
            return
        self._succeeded()
        self._publish('telemetry/gps', json.dumps(message))
        history.record(history.fields_of('gps', {key: message[key] for key in FIELDS}))
        if message['fix'] and message['on_s'] is not None and not self._first_fix:
            self._first_fix = True
            log.info("GNSS: first fix %s s after switching on, from %s satellites, HDOP %s",
                     message['on_s'], message['satellites_used'], message['hdop'])

    def _failed(self, what, error):
        self._failures.failed(error)
        text = "GPS: %s failed: %s" % (what, error)
        if text != self._last_error:  # once on errors, not every round
            self._last_error = text
            self._publish('errors', text)

    def _succeeded(self):
        self._failures.succeeded()
        self._last_error = None


def _cell(location_3gpp):
    """The cell the modem is on, from ModemManager's 3GPP location, or None."""
    if location_3gpp is None:
        return None
    return {'operator': location_3gpp.get_operator_code() or None,
            'lac': location_3gpp.get_location_area_code(),
            'tac': location_3gpp.get_tracking_area_code(),
            'cell_id': location_3gpp.get_cell_id()}

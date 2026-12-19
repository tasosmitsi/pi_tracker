"""
Telemetry kept while the tracker can't reach the broker. Each telemetry round
then reads only the fields in history.fields and keeps them with their time:
in memory for the automatic send (history.send), and in a file as it goes
(history.save). The outage ends at the first round back online: its newest
readings go out on history, retained, and its file is renamed after its first
and last reading's time. send_history sends saved readings on history/saved.
"""
import collections
import datetime
import itertools
import json
import logging
import math
import os
import threading
import time

from pi_tracker import settings
from pi_tracker.failure_log import FailureLog

log = logging.getLogger(__name__)

current = None  # the History, or None while it's off; main.py sets it

TOPIC = 'history'              # the automatic send, retained
SAVED_TOPIC = 'history/saved'  # send_history, in parts
LIST_TOPIC = 'history/list'    # list_history
DIRECTORY = 'history'          # in state.directory
STARTUP_GRACE_S = 120          # after a start, offline is an outage only once connected, or after this
MQTT_ERR_SUCCESS = 0           # paho's code for a message it has taken
STAMP = '%Y-%m-%dT%H-%M-%SZ'   # times in file names: UTC, without colons
RECORDING = '.jsonl.part'      # <first>.jsonl.part: an outage going on
SAVED = '.jsonl'               # <first>_<last>.jsonl: one that ended
LIMITS = ('max_readings', 'part_readings', 'max_send_readings')  # history settings of at least 1

# A saved outage: its first and last reading's time, its file, and how many of its readings were asked for
Outage = collections.namedtuple('Outage', 'start end path readings')


def from_settings(cfg, state_dir, known_fields):
    """The History that config.yml asks for, or None when it's off."""
    fields = []
    for name in cfg.fields:
        if name in known_fields:
            fields.append(name)
        else:
            log.warning("history.fields: %r isn't a telemetry field, left out", name)
    if not fields or not (cfg.send or cfg.save):
        log.info("History off: %s", "no fields to keep" if not fields else "history.send and history.save are both off")
        return None
    limits = {}
    for name in LIMITS:
        limits[name] = getattr(cfg, name)
        if limits[name] < 1:
            limits[name] = getattr(settings.HistorySettings(), name)
            log.warning("history.%s should be at least 1, not %d; using %d", name, getattr(cfg, name), limits[name])
    return History(fields, send=cfg.send, directory=os.path.join(state_dir, DIRECTORY) if cfg.save else None,
                   **limits)


class History:
    def __init__(self, fields, send=True, directory=None, max_readings=2000, part_readings=2000,
                 max_send_readings=50000, now=None, clock=time.monotonic):
        self.fields = tuple(fields)
        self.saves = directory is not None
        self.part_readings = part_readings          # send_history: readings per message
        self.max_send_readings = max_send_readings  # send_history: more than this is refused
        self._dir = directory
        self._readings = collections.deque(maxlen=max_readings) if send else None  # the newest, for the automatic send
        self._now = now or (lambda: datetime.datetime.now(datetime.timezone.utc))
        self._clock = clock
        self._grace_until = clock() + STARTUP_GRACE_S
        self._lock = threading.Lock()  # the telemetry timer on the main loop, the commands on paho's thread
        self._start = self._last = None  # the outage going on: its first and last reading's time
        self._full = False  # True once the warning that the oldest go has been logged
        self._file_failures = FailureLog('Saving the history', log)
        if self.saves:
            self._resume()

    def record(self, values):
        """Keeps one offline round's values, with the time now."""
        with self._lock:
            if self._start is None and self._clock() < self._grace_until:
                return  # just started: the modem, the tunnel and MQTT may still be coming up
            now = self._now()
            if self._start is None:
                self._start = now
                log.info("Offline: keeping %s each telemetry round, %s", ', '.join(self.fields), self._where())
            self._last = now
            reading = {'time': _iso(now), **values}
            if self._readings is not None:
                self._keep(reading)
            if self.saves:
                self._append(reading)

    def back_online(self, mqtt_client):
        """Ends the outage going on, if any: its newest readings go out on history, and its file gets its last
        time in its name."""
        with self._lock:
            self._grace_until = 0  # connected: from now on, offline is an outage at once
            if self._start is None:
                return
            if self._readings:
                readings = list(self._readings)
                # Retained: a subscriber that connects later still gets it, until the next outage replaces it.
                # start and end are the outage's: before the first reading if the oldest went
                rc = _publish(mqtt_client, TOPIC, {'start': _iso(self._start), 'end': _iso(self._last),
                                                  'readings': readings}, retain=True)
                if rc != MQTT_ERR_SUCCESS:
                    log.warning("Publishing the %d readings kept while offline failed (%s); the next round tries again",
                                len(readings), rc)
                    return
                log.info("Sent %d readings kept while offline on %s", len(readings), TOPIC)
                self._readings.clear()
                self._full = False
            if self.saves:
                self._close(self._start, self._last)
            self._start = self._last = None

    def saved(self, start=None, end=None):
        """The saved outages that reach into start..end (UTC, inclusive; None leaves that end open), oldest
        first, each with how many of its readings are in that range. One still going on counts too."""
        if not self.saves:
            return []
        with self._lock:
            try:
                names = sorted(os.listdir(self._dir))
            except FileNotFoundError:
                return []
            outages = []
            for name in names:
                span = self._span(name)
                if span is not None and (end is None or span[0] <= end) and (start is None or span[1] >= start):
                    path = os.path.join(self._dir, name)
                    outages.append(Outage(*span, path, sum(1 for _ in _between(path, start, end, warn=False))))
            return outages

    def send_saved(self, mqtt_client, outages, start=None, end=None):
        """Publishes the readings of `outages` from start to end on history/saved, not retained, in parts of
        at most part_readings, numbered across them all. Returns how many parts went and how many there were."""
        parts = sum(math.ceil(outage.readings / self.part_readings) for outage in outages)
        part = 0
        for outage in outages:
            readings = itertools.islice(_between(outage.path, start, end), outage.readings)
            while chunk := list(itertools.islice(readings, self.part_readings)):
                part += 1
                rc = _publish(mqtt_client, SAVED_TOPIC, {'part': part, 'parts': parts, 'start': _iso(outage.start),
                                                         'end': _iso(outage.end), 'readings': chunk}, retain=False)
                if rc != MQTT_ERR_SUCCESS:
                    log.warning("Publishing part %d of %d on %s failed: %s", part, parts, SAVED_TOPIC, rc)
                    return part - 1, parts
        return part, parts

    def publish_list(self, mqtt_client, outages):
        """Publishes `outages` on history/list: file, start, end and readings. Returns paho's rc."""
        return _publish(mqtt_client, LIST_TOPIC, [
            {'file': os.path.basename(outage.path), 'start': _iso(outage.start), 'end': _iso(outage.end),
             'readings': outage.readings} for outage in outages], retain=False)

    def _where(self):
        where = []
        if self._readings is not None:
            where.append("to send once back online")
        if self.saves:
            where.append("in " + self._recording_path())
        return " and ".join(where)

    def _keep(self, reading):
        if len(self._readings) == self._readings.maxlen and not self._full:
            log.warning("%d readings kept for sending while offline: from now on the oldest go%s",
                        len(self._readings), " (the file keeps them all)" if self.saves else "")
            self._full = True
        self._readings.append(reading)

    def _append(self, reading):
        try:
            os.makedirs(self._dir, exist_ok=True)
            with open(self._recording_path(), 'a') as f:
                f.write(json.dumps(reading) + '\n')
        except OSError as e:
            self._file_failures.failed(e)
        else:
            self._file_failures.succeeded()

    def _recording_path(self, start=None):
        return os.path.join(self._dir, _stamp(start or self._start) + RECORDING)

    def _close(self, start, last):
        """<first>.jsonl.part becomes <first>_<last>.jsonl."""
        recording = self._recording_path(start)
        saved = os.path.join(self._dir, f'{_stamp(start)}_{_stamp(last)}{SAVED}')
        try:
            os.replace(recording, saved)
        except FileNotFoundError:
            return  # nothing could be written; the log has why
        except OSError as e:
            log.error("Can't rename the history file %s: %s", recording, e)
            return
        log.info("Saved the outage in %s", saved)

    def _resume(self):
        """Outages still going on when the tracker stopped: the newest carries on, any older ones are closed."""
        try:
            names = sorted(name for name in os.listdir(self._dir) if name.endswith(RECORDING))
        except FileNotFoundError:
            return
        except OSError as e:
            log.error("Can't read the history folder %s: %s", self._dir, e)
            return
        going_on = []
        for name in names:
            path = os.path.join(self._dir, name)
            try:
                going_on.append((_from_stamp(name[:-len(RECORDING)]), path))
            except ValueError:
                log.warning("Not a history file, left alone: %s", path)
        for start, path in going_on[:-1]:
            self._close(start, _last_time(path, start))
        if going_on:
            start, path = going_on[-1]
            _end_line(path)
            last = start
            for reading in _readings(path):
                last = _time_of(reading, last)
                if self._readings is not None:
                    self._readings.append(reading)
            self._start, self._last = start, last
            log.info("The outage from %s goes on in %s", _iso(start), path)

    def _span(self, name):
        """A history file's first and last reading's time, or None for another file."""
        try:
            if name.endswith(SAVED):
                first, last = name[:-len(SAVED)].split('_')
                return _from_stamp(first), _from_stamp(last)
            if name.endswith(RECORDING):
                first = _from_stamp(name[:-len(RECORDING)])
                return first, _last_time(os.path.join(self._dir, name), first)
        except ValueError:
            pass
        return None


def time_range(start, end=None):
    """send_history's and list_history's FROM and TO as UTC datetimes, both inclusive. A date stands for its
    whole day, a time without an offset is UTC, and without TO the range ends with FROM's day."""
    first, _ = _parse(start)
    if end is None:
        last = datetime.datetime.combine(first.date(), datetime.time.max, first.tzinfo)
    else:
        last, is_date = _parse(end)
        if is_date:
            last = datetime.datetime.combine(last.date(), datetime.time.max, last.tzinfo)
    first, last = first.astimezone(datetime.timezone.utc), last.astimezone(datetime.timezone.utc)
    if last < first:
        raise ValueError(f"{end} is before {start}.")
    return first, last


def _parse(text):
    """A date (its start, UTC) or a time; and whether it was a date."""
    try:
        return datetime.datetime.combine(datetime.date.fromisoformat(text), datetime.time.min,
                                         datetime.timezone.utc), True
    except ValueError:
        pass
    for parse in (_from_iso, _from_stamp):
        try:
            moment = parse(text)
            break
        except ValueError:
            continue
    else:
        raise ValueError(f"can't read {text} as a date or a time: 2026-12-08, or 2026-12-08T10:00 "
                         "(UTC, unless it ends in an offset like +02:00).")
    return (moment if moment.tzinfo else moment.replace(tzinfo=datetime.timezone.utc)), False


def _from_iso(text):
    if text[-1:] in ('Z', 'z'):
        text = text[:-1] + '+00:00'
    return datetime.datetime.fromisoformat(text)


def _iso(moment):
    return moment.isoformat(timespec='seconds')


def _stamp(moment):
    return moment.strftime(STAMP)


def _from_stamp(text):
    return datetime.datetime.strptime(text, STAMP).replace(tzinfo=datetime.timezone.utc)


def _time_of(reading, default):
    try:
        return _from_iso(reading['time'])
    except (KeyError, TypeError, ValueError):
        return default


def _readings(path, warn=True):
    """The readings in a history file, one at a time. A line cut off by a power cut isn't one."""
    try:
        with open(path, errors='replace') as f:
            for line in f:
                if not line.strip():
                    continue
                try:
                    reading = json.loads(line)
                except ValueError:
                    if warn:
                        log.warning("%s: left out a reading that was cut off: %r", path, line[:60])
                    continue
                yield reading
    except FileNotFoundError:
        return
    except OSError as e:
        log.error("Can't read the history file %s: %s", path, e)


def _between(path, start, end, warn=True):
    """The readings in a history file from start to end (None leaves that end open)."""
    for reading in _readings(path, warn):
        if start is None and end is None:
            yield reading
            continue
        moment = _time_of(reading, None)
        if moment is not None and (start is None or moment >= start) and (end is None or moment <= end):
            yield reading


def _last_time(path, default):
    """The time of the last reading in a history file, or `default` if it has none."""
    last = default
    for reading in _readings(path, warn=False):
        last = _time_of(reading, last)
    return last


def _end_line(path):
    """Ends a reading cut off by a power cut, so the next one starts on a line of its own."""
    try:
        with open(path, 'rb+') as f:
            if f.seek(0, os.SEEK_END) == 0:
                return
            f.seek(-1, os.SEEK_END)
            if f.read(1) != b'\n':
                f.write(b'\n')
    except OSError as e:
        log.error("Can't carry on the history file %s: %s", path, e)


def _publish(mqtt_client, topic, payload, retain):
    """paho's rc for the message, or the exception publish() raised."""
    cfg = settings.current.mqtt
    try:
        return mqtt_client.publish(cfg.client_id + '/' + topic, json.dumps(payload), qos=cfg.qos, retain=retain).rc
    except Exception as e:
        return e

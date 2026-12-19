"""
Telemetry kept with its time, each field as it goes out (or would, offline):

- The disk log (history in config.yml) saves history.fields to a file a day,
  with the state (pi_tracker/system_state.py) at the top and on every
  change. With history.enabled it saves all the time, otherwise only during
  an outage. Days older than history.keep_days are compressed into archive/.
  send_history and list_history read it.
- The outage memory (outage in config.yml) keeps outage.fields while
  offline, the newest outage.max_readings, and sends them on history,
  retained, at the first telemetry round back online.
"""
import bz2
import collections
import datetime
import itertools
import json
import logging
import math
import os
import re
import shutil
import threading
import time

from pi_tracker import settings, system_state
from pi_tracker.failure_log import FailureLog

log = logging.getLogger(__name__)

current = None  # the History, or None while it keeps nothing; main.py sets it

TOPIC = 'history'              # the outage memory, retained
SAVED_TOPIC = 'history/saved'  # send_history, in parts
LIST_TOPIC = 'history/list'    # list_history
DIRECTORY = 'history'          # in state.directory: the day files
ARCHIVE = 'archive'            # in DIRECTORY: the day files compressed
STARTUP_GRACE_S = 120          # after a start, offline is an outage only once connected, or after this
MQTT_ERR_SUCCESS = 0           # paho's code for a message it has taken
MB = 1024 * 1024
DAY_FILE = re.compile(r'(\d{4}-\d{2}-\d{2})(?:_(\d+))?\.jsonl')  # 2026-12-08.jsonl, past max_file_mb _2, _3...
STATE_LINE = b'{"state": '     # how a state line starts, so a file's readings can be counted fast
LIMITS = {'history': ('max_file_mb', 'keep_days', 'part_readings', 'max_send_readings'),
          'outage': ('max_readings',)}  # settings of at least 1


def from_settings(history_cfg, outage_cfg, state_dir, known_fields):
    """The History that config.yml asks for, or None when it keeps nothing."""
    disk = outage = None
    fields = _known(history_cfg.fields, 'history.fields', known_fields)
    if fields:
        disk = DiskLog(os.path.join(state_dir, DIRECTORY), fields, enabled=history_cfg.enabled,
                       **_limits('history', history_cfg, settings.HistorySettings()))
        log.info("History: saving %s in %s %s", ', '.join(disk.fields), disk.directory,
                 "all the time" if disk.enabled else "during outages")
    fields = _known(outage_cfg.fields, 'outage.fields', known_fields) if outage_cfg.enabled else []
    if fields:
        outage = OutageMemory(fields, **_limits('outage', outage_cfg, settings.OutageSettings()))
        log.info("History: keeping %s while offline, to send once back", ', '.join(outage.fields))
    if disk is None and outage is None:
        log.info("History off: no fields to save or keep")
        return None
    return History(disk, outage)


def _known(names, setting, known_fields):
    fields = []
    for name in names:
        if name in known_fields:
            fields.append(name)
        else:
            log.warning("%s: %r isn't a telemetry field, left out", setting, name)
    return fields


def _limits(section, cfg, defaults):
    limits = {}
    for name in LIMITS[section]:
        limits[name] = getattr(cfg, name)
        if limits[name] < 1:
            limits[name] = getattr(defaults, name)
            log.warning("%s.%s should be at least 1, not %d; using %d", section, name, getattr(cfg, name),
                        limits[name])
    return limits


def fields_of(source, values):
    """A telemetry message's values as fields: <source>.<key>, the source being its topic after telemetry/
    with dots for slashes."""
    return {f'{source}.{key}': value for key, value in values.items()}


_record_failures = FailureLog('Keeping the history', log)


def record(values):
    """Hands fields that just went out as telemetry to the History, if there is one. Never raises: the
    telemetry carries on whatever happens here."""
    if current is None:
        return
    try:
        current.record(values)
    except Exception as e:
        _record_failures.failed(e)
    else:
        _record_failures.succeeded()


class History:
    """Hands each reading to the disk log while it's on, and during an outage to the outage memory."""

    def __init__(self, disk=None, outage=None, now=None, clock=time.monotonic, online=system_state.online):
        self.disk = disk      # the DiskLog, or None without history.fields
        self.outage = outage  # the OutageMemory, or None while it's off
        self._now = now or (lambda: datetime.datetime.now(datetime.timezone.utc))
        self._clock = clock
        self._online = online
        self._grace_until = clock() + STARTUP_GRACE_S
        self._was_in_outage = False  # at the last reading, for the log

    def in_outage(self):
        """Offline, except just after a start: until the first connection, or STARTUP_GRACE_S."""
        return not self._online() and self._clock() >= self._grace_until

    def wanted(self):
        """The fields that record() keeps now."""
        outage = self.in_outage()
        names = []
        if self.disk is not None and (self.disk.enabled or outage):
            names += self.disk.fields
        if self.outage is not None and outage:
            names += self.outage.fields
        return list(dict.fromkeys(names))

    def record(self, values):
        """Keeps what the disk log and the outage memory want now of `values`, fields that just went out."""
        now = self._now()
        outage = self.in_outage()
        if outage and not self._was_in_outage:
            plan = self._outage_plan()
            if plan:
                log.info("Offline: %s", plan)
        self._was_in_outage = outage
        if self.outage is not None and outage:
            self.outage.keep(values, now)
        if self.disk is not None:
            if self.disk.enabled or outage:
                self.disk.save(values, now)
            self.disk.archive_old(now.date())

    def back_online(self, mqtt_client):
        """Connected: what the outage memory kept goes out. Each telemetry round online calls it."""
        self._grace_until = 0  # from now on, offline is an outage at once
        if self.outage is not None:
            self.outage.send(mqtt_client)

    def _outage_plan(self):
        plan = []
        if self.outage is not None:
            plan.append(f"keeping {', '.join(self.outage.fields)} to send once back")
        if self.disk is not None and not self.disk.enabled:
            plan.append(f"saving {', '.join(self.disk.fields)} in {self.disk.directory}")
        return "; ".join(plan)


class OutageMemory:
    """The outage fields while offline, the newest max_readings, for sending on history once back."""

    def __init__(self, fields, max_readings=2000):
        self.fields = tuple(fields)
        self._readings = collections.deque(maxlen=max_readings)
        self._lock = threading.Lock()  # readings come from the main loop and the sensor thread
        self._start = self._end = None  # the outage's first and last reading's time
        self._full = False  # True once the warning that the oldest go has been logged

    def keep(self, values, now):
        reading = _pick(values, self.fields)
        if not reading:
            return
        with self._lock:
            if self._start is None:
                self._start = now
            self._end = now
            if len(self._readings) == self._readings.maxlen and not self._full:
                log.warning("%d readings kept while offline: from now on the oldest go", len(self._readings))
                self._full = True
            self._readings.append({'time': _iso_ms(now), **reading})

    def send(self, mqtt_client):
        """What it kept goes out on history, then it's forgotten. If paho doesn't take it, the next call tries
        again."""
        with self._lock:
            if not self._readings:
                return
            readings = list(self._readings)
            # Retained: a subscriber that connects later still gets it, until the next outage replaces it.
            # start and end are the outage's: before the first reading if the oldest went
            rc = _publish(mqtt_client, TOPIC, {'start': _iso(self._start), 'end': _iso(self._end),
                                              'readings': readings}, retain=True)
            if rc != MQTT_ERR_SUCCESS:
                log.warning("Publishing the %d readings kept while offline failed (%s); the next round tries again",
                            len(readings), rc)
                return
            log.info("Sent %d readings kept while offline on %s", len(readings), TOPIC)
            self._readings.clear()
            self._start = self._end = None
            self._full = False


class DiskLog:
    """The history on disk: a file a day (UTC) of JSON lines, a reading per line, and a state line at the top
    and wherever the state changed. Past max_file_mb the day goes on in a next file."""

    def __init__(self, directory, fields, enabled=False, max_file_mb=50, keep_days=30, part_readings=2000,
                 max_send_readings=50000, state=system_state.now, run=None):
        self.directory = directory
        self.archive = os.path.join(directory, ARCHIVE)
        self.fields = tuple(fields)
        self.enabled = enabled                      # off, it saves only during an outage
        self.part_readings = part_readings          # send_history: readings per message
        self.max_send_readings = max_send_readings  # send_history: more than this is refused
        self._max_bytes = max_file_mb * MB
        self._keep_days = keep_days
        self._state = state
        self._run = run or _in_background
        self._lock = threading.Lock()  # readings come from the main loop and the sensor thread
        self._day = self._number = self._path = None  # the file being written
        self._size = 0
        self._last_state = None   # the state the file says last; None puts one before the next reading
        self._archived_on = None  # the day archive_old() last started
        self._archiving = False
        self._failures = FailureLog('Saving the history', log)

    def save(self, values, now):
        """Appends the fields it saves of `values`, read at `now`, after a state line if the state changed."""
        reading = _pick(values, self.fields)
        if not reading:
            return
        moment = _iso_ms(now)
        line = json.dumps({'time': moment, **reading}) + '\n'
        with self._lock:
            try:
                if now.date() != self._day:
                    self._carry_on(now.date())
                elif self._size and self._size + len(line) > self._max_bytes:
                    self._start(self._day, self._number + 1, 0)
                state = self._state()
                data = line
                if state != self._last_state:
                    data = json.dumps({'state': state, 'time': moment}) + '\n' + line
                with open(self._path, 'a') as f:
                    f.write(data)
            except OSError as e:
                self._failures.failed(e)
                self._day = None  # the next save starts over: the file may end in half a line
                return
            self._failures.succeeded()
            self._size += len(data)
            self._last_state = state

    def _carry_on(self, day):
        """After a start or at midnight: the day's newest file goes on, or a next one past max_file_mb."""
        files = self._files(day, day)
        if not files:
            os.makedirs(self.directory, exist_ok=True)
            self._start(day, 1, 0)
            return
        _, number, path = files[-1]
        _end_line(path)
        size = os.path.getsize(path)
        if size >= self._max_bytes:
            self._start(day, number + 1, 0)
        else:
            self._start(day, number, size)

    def _start(self, day, number, size):
        self._day, self._number, self._size = day, number, size
        self._path = os.path.join(self.directory, day.isoformat() + (f'_{number}' if number > 1 else '') + '.jsonl')
        self._last_state = None  # each file starts with the state, and so does a restart

    def archive_old(self, today):
        """Once a day, in the background: the files older than keep_days are compressed into archive/."""
        with self._lock:
            if today == self._archived_on or self._archiving:
                return
            self._archived_on, self._archiving = today, True
        self._run(lambda: self._archive(today))

    def _archive(self, today):
        try:
            for _, _, path in self._files(last_day=today - datetime.timedelta(days=self._keep_days)):
                try:
                    self._archive_file(path)
                except OSError as e:
                    log.error("Can't archive %s: %s", path, e)
        except OSError as e:
            log.error("Can't read the history folder %s: %s", self.directory, e)
        finally:
            with self._lock:
                self._archiving = False

    def _archive_file(self, path):
        """archive/<name>.bz2, at bzip2's best; then the file goes."""
        with self._lock:
            if path == self._path:
                return  # the clock went back to its day, so it's being written again
        target = os.path.join(self.archive, os.path.basename(path) + '.bz2')
        if os.path.exists(target):
            log.warning("%s is archived already, so %s stays", target, path)
            return
        os.makedirs(self.archive, exist_ok=True)
        with open(path, 'rb') as src, bz2.open(target + '.part', 'wb', compresslevel=9) as dst:
            shutil.copyfileobj(src, dst, MB)
        os.replace(target + '.part', target)
        with self._lock:
            if path == self._path:
                return
            os.remove(path)
        log.info("Archived %s in %s", path, target)

    def summary(self, first=None, last=None):
        """list_history: the files from first's day to last's (None leaves that end open), each with its first
        and last reading's time and how many readings it holds."""
        files = []
        for _, _, path in self._files(first and first.date(), last and last.date()):
            try:
                readings = _count(path)
            except FileNotFoundError:
                continue  # archived just now
            files.append({'file': os.path.basename(path), 'start': _first_time(path), 'end': _last_time(path),
                          'readings': readings})
        return files

    def publish_list(self, mqtt_client, files):
        """Publishes summary()'s `files` on history/list. Returns paho's rc."""
        return _publish(mqtt_client, LIST_TOPIC, files, retain=False)

    def count(self, first, last, at_most):
        """How many readings there are from first to last; it stops counting past at_most."""
        return sum(1 for _ in itertools.islice(self._between(first, last, warn=False), at_most + 1))

    def send(self, mqtt_client, first, last, total):
        """send_history: the first `total` readings from first to last on history/saved, not retained, in parts
        of at most part_readings, numbered across them all. Each part starts with the state at its first
        reading. Returns how many parts went and how many there were."""
        parts = math.ceil(total / self.part_readings)
        readings = itertools.islice(self._between(first, last), total)
        for part in range(1, parts + 1):
            lines, shown = [], None
            for state, reading in itertools.islice(readings, self.part_readings):
                if state is not None and (shown is None or state['state'] != shown['state']):
                    lines.append(state)
                    shown = state
                lines.append(reading)
            if not lines:
                return part - 1, parts  # fewer than counted: archived in between
            rc = _publish(mqtt_client, SAVED_TOPIC, {'part': part, 'parts': parts, 'start': _iso(first),
                                                     'end': _iso(last), 'readings': lines}, retain=False)
            if rc != MQTT_ERR_SUCCESS:
                log.warning("Publishing part %d of %d on %s failed: %s", part, parts, SAVED_TOPIC, rc)
                return part - 1, parts
        return parts, parts

    def _between(self, first, last, warn=True):
        """(state, reading) for each reading from first to last, oldest first; state is the last state line
        before it in its file, or None."""
        start, end = _iso_ms(first), _iso_ms(last)  # the lines' times are UTC in one format: they compare as text
        for _, _, path in self._files(first.date(), last.date()):
            state = None
            for line in _lines(path, warn):
                if 'state' in line:
                    state = line
                elif isinstance(line.get('time'), str) and start <= line['time'] <= end:
                    yield state, line

    def _files(self, first_day=None, last_day=None):
        """The day files from first_day to last_day (None leaves that end open), oldest first, as
        (day, number, path)."""
        try:
            names = os.listdir(self.directory)
        except FileNotFoundError:
            return []
        files = []
        for name in names:
            match = DAY_FILE.fullmatch(name)
            if not match:
                continue
            try:
                day = datetime.date.fromisoformat(match[1])
            except ValueError:
                continue
            if (first_day is None or day >= first_day) and (last_day is None or day <= last_day):
                files.append((day, int(match[2] or 1), os.path.join(self.directory, name)))
        return sorted(files)


def _in_background(task):
    """Runs `task` in a thread of its own, at the lowest priority: compressing a day keeps the Pi Zero's one
    core busy for a while."""
    def run():
        try:
            os.setpriority(os.PRIO_PROCESS, threading.get_native_id(), 19)  # on Linux, this thread only
        except OSError as e:
            log.debug("Can't lower the archiving's priority: %s", e)
        task()
    threading.Thread(target=run, name='history-archive', daemon=True).start()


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
    try:
        moment = datetime.datetime.fromisoformat(text[:-1] + '+00:00' if text[-1:] in ('Z', 'z') else text)
    except ValueError:
        raise ValueError(f"can't read {text} as a date or a time: 2026-12-08, or 2026-12-08T10:00 "
                         "(UTC, unless it ends in an offset like +02:00).") from None
    return (moment if moment.tzinfo else moment.replace(tzinfo=datetime.timezone.utc)), False


def _pick(values, fields):
    return {name: values[name] for name in fields if name in values}


def _iso(moment):
    return moment.isoformat(timespec='seconds')


def _iso_ms(moment):
    return moment.isoformat(timespec='milliseconds')


def _lines(path, warn=True):
    """A history file's readings and state lines, one at a time. A line cut off by a power cut isn't one."""
    try:
        with open(path, errors='replace') as f:
            for text in f:
                if not text.strip():
                    continue
                try:
                    line = json.loads(text)
                except ValueError:
                    line = None
                if isinstance(line, dict):
                    yield line
                elif warn:
                    log.warning("%s: left out a line that was cut off: %r", path, text[:60])
    except FileNotFoundError:
        return
    except OSError as e:
        log.error("Can't read the history file %s: %s", path, e)


def _count(path):
    """How many readings a history file holds, without reading them one by one: its lines less its state
    lines."""
    lines = states = 0
    tail = b'\n'  # as if a line ended just before the file
    with open(path, 'rb') as f:
        while chunk := f.read(MB):
            data = tail + chunk
            lines += chunk.count(b'\n')
            states += data.count(b'\n' + STATE_LINE)
            tail = data[-len(STATE_LINE):]
    if not tail.endswith(b'\n'):
        lines += 1  # the last line, cut off
    return lines - states


def _first_time(path):
    """The time of a history file's first reading, or None."""
    for line in _lines(path, warn=False):
        if 'state' not in line:
            return line.get('time')
    return None


def _last_time(path):
    """The time of a history file's last reading, or None. Only its end is read."""
    try:
        with open(path, 'rb') as f:
            f.seek(max(0, f.seek(0, os.SEEK_END) - 65536))
            texts = f.read().decode(errors='replace').splitlines()
    except OSError as e:
        log.error("Can't read the history file %s: %s", path, e)
        return None
    for text in reversed(texts):
        try:
            line = json.loads(text)
        except ValueError:
            continue
        if isinstance(line, dict) and 'state' not in line:
            return line.get('time')
    return None


def _end_line(path):
    """Ends a line cut off by a power cut, so the next one starts on a line of its own."""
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

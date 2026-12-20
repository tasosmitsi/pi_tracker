"""
Settings for pi_tracker, read from config.yml.

Every setting has a default below, so config.yml only needs the values that
differ. A missing or unreadable config.yml, an unknown key or a value of the
wrong type is logged and the default is used instead.
"""
import dataclasses
import logging

import yaml

log = logging.getLogger(__name__)


@dataclasses.dataclass(frozen=True)
class MqttSettings:
    host: str = '192.168.178.203'
    port: int = 4433
    path: str = '/ws'                   # WebSocket path
    client_id: str = 'pi0w'             # also the first level of every topic
    keepalive_s: int = 60
    qos: int = 1
    retain: bool = False
    ca_certs: str = 'certs/ca_certificate.crt'
    certfile: str = 'certs/client_certificate.crt'
    keyfile: str = 'certs/client_private.key'
    reconnect_min_s: int = 1            # wait before retrying a connection; it doubles after each failure...
    reconnect_max_s: int = 120          # ...up to this
    session_expiry_s: int = 604800      # while offline, the broker keeps the session and queues QoS 1 commands this long
    will_delay_s: int = 30              # the broker waits this long before publishing the offline Last Will


@dataclasses.dataclass(frozen=True)
class IntervalSettings:
    telemetry_s: int = 5                # GLib timers only take whole seconds
    button_poll_s: int = 2              # SW2, polled while the alarm is disarmed; at most 10
    bike_battery_s: int = 1
    thermostat_s: int = 1
    sensor_loop_s: float = 0.5
    gps_s: int = 10                     # the GNSS, read and published on telemetry/gps


@dataclasses.dataclass(frozen=True)
class LogSettings:
    level: str = 'INFO'
    file_max_kb: int = 1024             # logs/pi_tracker.log rotates at this size...
    file_backups: int = 5               # ...keeping this many old files


@dataclasses.dataclass(frozen=True)
class StateSettings:
    # Where the app keeps the files it writes, such as the alarm state. It is
    # outside the repo so autosync's `rsync --delete` can't remove them.
    directory: str = '~/.local/state/pi_tracker'


@dataclasses.dataclass(frozen=True)
class HeaterSettings:
    setpoint_c: float = 45.0            # heater_on holds the hottest thermistor here: the FET goes off at this...
    hysteresis_c: float = 1.0           # ...and on again this far below it
    cutoff_c: float = 55.0              # however it was switched on, the heater goes off completely at this


@dataclasses.dataclass(frozen=True)
class BikeBatterySettings:
    off_below_v: float = 20.0           # the bike battery counts as off below this...
    on_from_v: float = 40.0             # ...and as on from this; a voltage in between changes nothing
    settle_s: float = 3.0               # a change counts once the readings have agreed this long
    post_while_off_s: int = 300         # while it's off, its reading goes out this often


@dataclasses.dataclass(frozen=True)
class HistorySettings:
    # Telemetry saved to disk, a file a day; see pi_tracker/history.py
    enabled: bool = False               # saves all the time; off, only during an outage
    fields: list = dataclasses.field(default_factory=lambda: ['bike_battery.current_a',
                                                              'power_management.battery_current'])
    max_file_mb: int = 50               # past this, the day goes on in a next file
    keep_days: int = 30                 # older days are compressed into <state.directory>/history/archive
    part_readings: int = 2000           # send_history: readings per message
    max_send_readings: int = 50000      # send_history: a range with more than this is refused


@dataclasses.dataclass(frozen=True)
class OutageSettings:
    # Telemetry kept in memory while offline, sent once back; see pi_tracker/history.py
    enabled: bool = True
    fields: list = dataclasses.field(default_factory=lambda: ['power_management.battery_current'])
    max_readings: int = 2000            # the newest this many


@dataclasses.dataclass(frozen=True)
class GpsSettings:
    # The modem's GNSS; see pi_tracker/tracking/gps.py
    enabled: bool = True                # on from the start; gps_on and gps_off switch it until a restart


@dataclasses.dataclass(frozen=True)
class Settings:
    mqtt: MqttSettings = dataclasses.field(default_factory=MqttSettings)
    intervals: IntervalSettings = dataclasses.field(default_factory=IntervalSettings)
    log: LogSettings = dataclasses.field(default_factory=LogSettings)
    state: StateSettings = dataclasses.field(default_factory=StateSettings)
    heater: HeaterSettings = dataclasses.field(default_factory=HeaterSettings)
    bike_battery: BikeBatterySettings = dataclasses.field(default_factory=BikeBatterySettings)
    history: HistorySettings = dataclasses.field(default_factory=HistorySettings)
    outage: OutageSettings = dataclasses.field(default_factory=OutageSettings)
    gps: GpsSettings = dataclasses.field(default_factory=GpsSettings)


current = Settings()


def load(path):
    """Read `path` and return a Settings, using defaults for anything missing or wrong."""
    try:
        with open(path) as f:
            raw = yaml.safe_load(f)
    except FileNotFoundError:
        log.warning("%s not found, using the default settings", path)
        raw = None
    except (OSError, yaml.YAMLError) as e:
        log.error("Can't read %s, using the default settings: %s", path, e)
        raw = None

    if raw is None:  # also what an empty file gives
        raw = {}
    return _build(Settings, raw, path, '')


def _build(cls, raw, path, prefix):
    if not isinstance(raw, dict):
        log.error("%s: %s should be a mapping, using its defaults", path, prefix.rstrip('.') or 'the file')
        raw = {}

    names = [f.name for f in dataclasses.fields(cls)]
    for key in raw:
        if key not in names:
            log.warning("%s: unknown setting %s%s, ignored", path, prefix, key)

    defaults = cls()
    values = {}
    for name in names:
        if name not in raw:
            continue
        default = getattr(defaults, name)
        value = raw[name]
        if dataclasses.is_dataclass(default):
            values[name] = _build(type(default), value, path, prefix + name + '.')
        elif _same_type(value, default):
            values[name] = type(default)(value)
        else:
            log.warning("%s: %s%s should be %s, not %r; using %r",
                        path, prefix, name, type(default).__name__, value, default)
    return cls(**values)


def _same_type(value, default):
    # bool is a subclass of int, so true/false must not pass as numbers
    if isinstance(default, bool) or isinstance(value, bool):
        return isinstance(default, bool) and isinstance(value, bool)
    if isinstance(default, float):
        return isinstance(value, (int, float))  # 1 is fine where 1.0 is expected
    return type(value) is type(default)

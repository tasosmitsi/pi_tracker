# pi_tracker

Anti-theft GPS tracker for an electric fatbike: a Raspberry Pi Zero W with a
PiJuice, a Waveshare Sense HAT (B) and an LTE modem, reporting over MQTT.

## Run
On the Pi, from the repo root (`config.yml` and `certs/` are read from there):

    python3 main.py

`PI_TRACKER_LOG_LEVEL=DEBUG python3 main.py` also logs the sensor readings.

Everything is logged to `logs/pi_tracker.log` in the folder the app runs in, and
run by hand it's printed as well. The file rotates at 1 MB and keeps 5 old ones
(`log` in `config.yml`). If you sync with autosync, exclude `logs/` from its rsync
(`--exclude 'logs/'`), or its `--delete` removes the Pi's logs.

## Run as a service
`deploy/pi-tracker/pi-tracker@.service` starts the tracker at boot, as your
user, from `~/pi_tracker` with the venv in `~/pi_tracker/.venv`. It restarts the
tracker when it fails or hangs. `deploy/deploy.sh` installs it (see Deploy);
enabling it is up to you:

    sh deploy/deploy.sh
    sudo systemctl enable --now pi-tracker@$USER

- Log: `tail -f ~/pi_tracker/logs/pi_tracker.log`. systemd's own lines (starts, restarts,
  watchdog timeouts) are in `journalctl -u pi-tracker@$USER`. State: `systemctl status pi-tracker@$USER`.
- After autosync has brought new code: `sudo systemctl restart pi-tracker@$USER`.
- Stop the service before running `python3 main.py` by hand. Two copies share the
  MQTT client id and keep pushing each other off the broker, and both drive the sensors.
- No venv? Change `ExecStart` in the unit to `/usr/bin/python3 main.py`.
- pip packages are in `requirements.txt`. PyGObject, libmm-glib
  (`gir1.2-modemmanager-1.0`), the PiJuice software and lgpio come from apt, so
  make the venv with `--system-site-packages`.

## Commands
Publish them to `<client_id>/command` (`pi0w/command`) with QoS 1, not retained.
Arguments, for a command that takes any, follow its name, separated by spaces.
Every command is defined in `pi_tracker/commands.py`; a new one goes there and
in this table (a test checks that the two match).

| Command | What it does |
|---|---|
| `arm_alarm` | arms the alarm; a press on the PiJuice's SW2 does too |
| `disarm_alarm` | disarms it; only possible over MQTT |
| `heater_on`, `heater_off` | the saddle heater's thermostat: `heater_on` switches the relay on and holds the hottest thermistor at 45 °C with the MOSFET; `heater_off` switches the MOSFET off, then the relay |
| `heater_relay_on`, `heater_relay_off` | by hand: the saddle heater's relay, on P1 of the Sense HAT (B), on while P1 is high (the relay board's jumpers on H). Off switches the FET off first |
| `heater_fet_on`, `heater_fet_off` | by hand: the saddle heater's MOSFET, on P0, fully on or off |
| `gps_on`, `gps_off` | switches the modem's GNSS on (and keeps it on) or off, until the next restart; see GPS |
| `list_history [FROM] [TO]` | lists the history's day files (all, without FROM) on `history/list`; see History |
| `send_history FROM [TO]` | sends the saved readings from FROM to TO on `history/saved`, in parts; see History |

- The new state goes out at once and with every telemetry round, on
  `telemetry/alarm_state` and `telemetry/heater` (`{"relay": 1, "fet": 0, "thermostat": 1, "paused": 0}`).
- SW2 is read every `intervals.button_poll_s` (2 s) while the alarm is
  disarmed, and not while it's armed: a press then does nothing, and
  `disarm_alarm` drops it, so it doesn't arm the alarm again afterwards.
  Armed, the PiJuice is still read at least every 10 s (by telemetry, or else
  by the button's timer): a PiJuice that hasn't heard from the Pi for 15 s can
  power-cycle it.
- The thermostat looks once a second (`intervals.thermostat_s`). It switches the
  MOSFET off once the hottest thermistor reaches `heater.setpoint_c` (45 °C), and
  on again `heater.hysteresis_c` (1 °C) below that. Every input in `CHANNELS`
  (`pi_tracker/sensors/thermistor.py`) counts, so leave out any input without an
  NTC: left floating, it reads about 120 °C.
- Unless every thermistor has a reading from the last 5 s, and none is open or
  shorted, the thermostat keeps the MOSFET off and says why on `pi0w/errors`.
- However the heater was switched on, a thermistor at `heater.cutoff_c` (55 °C)
  switches the MOSFET and the relay off, with a message on `pi0w/errors`.
  `heater_on` starts it again.
- The `heater_relay_*` and `heater_fet_*` commands still switch by hand. They end
  the thermostat, and take the MOSFET off unless they switch it on.
- Both outputs are off when the tracker starts, and switched off when it stops.
  Whether `heater_on` is on is saved in `heater.json`, next to `alarm.json` in
  `state.directory`, so after a restart or a reboot the thermostat carries on.
  Switching by hand isn't saved, and a cut-off saves it as off.
- The heater runs off the bike battery. Once the INA228 has read under
  `bike_battery.off_below_v` (20 V) for `bike_battery.settle_s` (3 s), or at
  start-up on its first reading, the heater pauses: MOSFET and relay off, and `"paused": 1`. `heater_on` is kept, and
  carries on once the battery reads `bike_battery.on_from_v` (40 V) again;
  switching on by hand is refused until then. While it's off, the thermistors
  aren't read, `telemetry/heater` and `telemetry/thermistor/*` stay quiet, and
  `telemetry/bike_battery` goes out every `bike_battery.post_while_off_s` (5 minutes).
- While the alarm is armed (or in panic) the heater pauses the same way
  (`"paused": 1`, switching on by hand refused), with the bike battery on or
  off, and the thermistors aren't read. `heater_on` is kept and carries on at
  `disarm_alarm`, or, with the bike battery off too, once that's back.
- A heater command published with retain on works once, when it arrives. The
  copy the broker keeps, and hands out again on every reconnect, is ignored.
- A command sent while the tracker is offline still arrives when it reconnects,
  so don't switch the heater on while `pi0w/status` says `offline`.

## GPS
The modem's GNSS, through ModemManager. With `gps.enabled` (on in `config.yml`)
the tracker switches it on at start-up and keeps it on, also after a modem reset
or a switch-off by hand; `gps_on` and `gps_off` switch it until the next restart.
Every `intervals.gps_s` (10 s) what it sees goes out on `telemetry/gps`, fix or not:

    {"fix": true, "time": "2026-12-19T15:52:41Z", "age_s": 0.6,
     "latitude": 48.1173, "longitude": 11.516667, "altitude_m": 545.4,
     "speed_kmh": 0.0, "course_deg": null, "fix_type": 3, "satellites_used": 8,
     "hdop": 0.9, "pdop": 1.6, "vdop": 1.3, "error_h_m": 4.2, "error_v_m": 7.5, "on_s": 47,
     "cell": {"operator": "20404", "lac": 0, "tac": 1234, "cell_id": 5678901},
     "in_view": {"gps": [[26, 62, 284, 44], [25, 18, 123, null]], "glonass": [[79, 55, 313, 38]]}}

- `fix` is the receiver's own verdict, and a generous one: 2 or 3 satellites,
  an HDOP of 500 and an altitude of −5 km still count. Judge a fix by
  `satellites_used` (4 or more), `hdop` (under about 5) and `error_h_m`, the
  modem's own estimate of its error in metres (Qualcomm's `$PQXFI`).
- `time` is the fix's, in UTC, and `age_s` how old it was when read, by the Pi's
  clock. ModemManager keeps the last sentence of each type, so when the GNSS
  stops delivering, the last fix keeps going out with a growing `age_s`.
- `in_view`, per system: `[id, elevation °, azimuth °, signal dB-Hz]`, with
  `null` where the receiver doesn't know yet. Under open sky, satellites high
  up come in at 40–50 dB-Hz.
- `on_s`: seconds since the tracker switched the GNSS on, for time-to-first-fix
  tests (`gps_off`, wait, `gps_on`); `null` if it was on already. The first fix
  is logged too.
- `cell`: the cell the modem is on, a rough position without a fix.
- The history can keep all of it but `cell` and `in_view`: `gps.latitude` and so
  on in `history.fields`.
- Switching the GNSS takes ModemManager's polkit action `Device.Control`, and
  reading it `Location`. Run as a service, outside a login session, the tracker
  may need the rule `deploy.sh` installs for them (see Deploy). Without them the
  error goes out on `errors`, once, and `telemetry/gps` stays quiet.
- The GNSS stays on when the tracker stops: `gps_off` first if it should be off.
- A message is about 0.5 kB, so every 10 s is about 4 MB a day.
- To see it on a map: Map, below.

## Map
`map/index.html` shows where the bike is: a pin at the newest fix on
`telemetry/gps`, a circle as wide as `error_h_m`, the trail, and the numbers
behind them. It only listens, to `telemetry/gps` and `status`.

Once, give the browser the certificates; a page can't read `certs/`:

1. Bundle the client certificate with its key (it asks for a password for the
   file), and import `certs/client.p12` among your own certificates (Firefox:
   Settings, Privacy & Security, View Certificates, Your Certificates; Chrome:
   Settings, Privacy and security, Security, Manage certificates). If the
   import says the password is wrong, add `-legacy` to the openssl line.

       openssl pkcs12 -export -in certs/client_certificate.crt \
           -inkey certs/client_private.key -name pi_tracker -out certs/client.p12

2. Trust the broker's certificate: import `certs/ca_certificate.crt` among the
   authorities, to identify websites. The browser then trusts whatever that CA
   signs. In Firefox, opening `https://192.168.178.203:4433/ws` once and
   accepting the risk trusts that address alone instead.

Then serve the page and open http://localhost:8000:

    python3 -m http.server --bind 127.0.0.1 --directory map 8000

- Not as a file: OpenStreetMap's tile servers want a Referer, which a page
  opened from a file doesn't send. `--bind 127.0.0.1` keeps it off the LAN.
- When the browser asks for a certificate, pick `pi_tracker`.
- It connects where the tracker does (`mqtt` in `config.yml`). For another
  broker or client_id: `?broker=wss://host:port/path&prefix=name`.
- Its client id is `pi0w-map-` and a random suffix, so it never takes over the
  tracker's connection.
- The pin turns pale while the newest message has no fix, and a gap of over a
  minute shows in red. The last fix stays in the browser for the next visit.
- The certificate is the tracker's own, so the browser could send commands
  with it too. If you can sign certificates, give the map its own, allowed
  only to read.
- The tiles come from OpenStreetMap, which so sees the area you look at.
  Leaflet and MQTT.js come from unpkg.com, pinned by integrity hashes: the
  browser refuses a changed file.

## History
Telemetry kept with its time, each field as it goes out (or would, while
offline): the bike battery's every second and the rest every 5 seconds; while
the bike battery is off, its own every 5 minutes and the heater's and the
thermistors' not at all; while the alarm is armed, the thermistors' not at
all. It comes in two parts, each with fields of its own
(config.yml):

    history:                     # saved to disk
      enabled: false             # true: all the time; false: only during an outage
      fields:
        - bike_battery.current_a
        - power_management.battery_current
      max_file_mb: 50            # past this, the day goes on in a next file
      keep_days: 30              # older days are compressed into <state.directory>/history/archive
      part_readings: 2000        # send_history: readings per message, on history/saved
      max_send_readings: 50000   # send_history: a range with more than this is refused

    outage:                      # kept in memory while offline, sent once back
      enabled: true
      fields:
        - power_management.battery_current
      max_readings: 2000         # the newest this many

- **Fields:** any field of the telemetry topics, named after its topic: the
  topic without `telemetry/`, slashes as dots, then the field. For example
  `power_management.io_current`, `modem.signal_quality`, `heater.relay`,
  `bike_battery.voltage_v`, `thermistor.AIN0.temperature_c`, and `alarm_state`
  on its own. A reading holds the fields that went out together: the bike
  battery's, one thermistor's, or a telemetry round's (alarm, heater, modem,
  PiJuice). Offline, a round's field that couldn't be read is `null`.
- **On disk** (`history`), in `<state.directory>/history`: a file a day (UTC)
  such as `2026-12-08.jsonl`, a reading per line. Past `max_file_mb` the day
  goes on in `2026-12-08_2.jsonl`. The state comes first in each file, and
  again wherever it changed:

      {"state": {"alarm": "armed", "link": "offline", "bike_battery": "on"}, "time": "2026-12-08T10:00:00.012+00:00"}
      {"time": "2026-12-08T10:00:00.012+00:00", "bike_battery.current_a": 3.2}

  The state's factors are in `pi_tracker/system_state.py`: `alarm` (disarmed,
  armed), `link` (online or offline: connected to the broker or not) and
  `bike_battery` (on, off). After a restart the day's file carries on, after
  a state line. Days older than `keep_days` are compressed with bzip2 into
  `history/archive/` (`2026-11-08.jsonl.bz2`) and never deleted: copy them
  with `scp <user>@<pi>:.local/state/pi_tracker/history/archive/*.bz2 .`
  and read them with `bzcat`.
- **Outage memory** (`outage`): during an outage its fields are kept in
  memory, the newest `max_readings`, and sent on `history` at the first round
  back online, before its telemetry, in one message:

      {"start": "2026-12-08T10:02:10+00:00", "end": "2026-12-08T11:01:20+00:00",
       "readings": [{"time": "2026-12-08T10:02:10.250+00:00", "power_management.battery_current": 420}, ...]}

  `start` and `end` are the outage's: in a longer one the first reading comes
  after `start`. Retained, so a subscriber that connects later still gets it,
  until the next outage replaces it. A restart forgets it; the disk doesn't.
- **Commands**, on what's on disk:
  - `list_history [FROM] [TO]` publishes the day files on `history/list`
    (all, or those of the days from FROM to TO): each one's name, first and
    last reading, and how many readings it holds.
  - `send_history FROM [TO]` sends the readings from FROM to TO on
    `history/saved`, not retained, in parts of `history.part_readings`:

        {"part": 1, "parts": 4, "start": "2026-12-08T00:00:00+00:00", "end": "2026-12-08T23:59:59+00:00",
         "readings": [{"state": {...}, "time": "..."}, {"time": "...", "bike_battery.current_a": 3.2}, ...]}

    `part` and `parts` count across everything the command sends, so you can
    tell whether you got it all; `start` and `end` are the range asked for.
    Each part starts with the state at its first reading, and has a state
    line wherever it changed. A range with more than
    `history.max_send_readings` readings is refused on `errors`.
  - FROM and TO are a date (`2026-12-08`: from its start, or to its end) or a
    time (`2026-12-08T10:00`), UTC unless they end in an offset like
    `+02:00`. Without TO the range ends with FROM's day, so
    `send_history 2026-12-08` sends that day's readings.
- The tracker notices an outage about two keepalives after it last heard from
  the broker (2 minutes at `mqtt.keepalive_s` 60). The rounds before that go
  out as usual, but late: paho sends them once it's back.
- For 2 minutes after a start, or until MQTT connects, being offline isn't an
  outage yet: the modem, the tunnel and MQTT are still coming up.

## Deploy
`deploy/deploy.sh`, run on the Pi, installs the system files in `deploy/`, only
those that changed, and installs `wireguard-tools` and `nftables` if they're missing:

| From `deploy/` | To | Then |
|---|---|---|
| `pi-tracker/pi-tracker@.service` | `/etc/systemd/system/` | not enabled: that's yours |
| `polkit/pi-tracker.rules` | `/etc/polkit-1/rules.d/50-pi-tracker.rules` | with your user put in: the tracker's rights to the GNSS |
| `ssh-firewall/ssh-firewall.nft`, `.service` | `/etc/`, `/etc/systemd/system/` | enabled and loaded |
| `wireguard/wg0.conf` (yours, not in git) | `/etc/wireguard/` | the tunnel home, enabled and started |
| `wireguard/wg-home-check`, `.service`, `.timer` | `/usr/local/sbin/`, `/etc/systemd/system/` | the timer, enabled with the tunnel |

- Run it on the Pi after a sync that changed `deploy/`; `sh deploy/deploy.sh`
  asks sudo itself. Run it as yourself, not as root: the GPS rule is for the
  user who runs it, as the tracker runs as you. autosync can run it after every sync: uncomment the `ssh`
  line in `autosync.sh.example`. That needs sudo without a password on the Pi.
- With the overlay file system on, it installs nothing, since it wouldn't
  survive a reboot, and lists what's out of date instead. To install for good:
  overlay off, reboot, sync, overlay back on.
- To try it first, with the overlay on: `sh deploy/deploy.sh --try` installs
  into RAM. Later syncs keep the trial going, and the next reboot undoes all of
  it. On the PiVPN box, `install.sh --try` only loads the rules, until the box reboots.
- `wireguard/wg0.conf` holds the tunnel's keys, so it's in `.gitignore`. Make it
  from `wireguard/wg0.conf.example` and `chmod 600` it; autosync copies it like `certs/`.
- The SSH firewall lets new SSH connections in only through the tunnel (`wg0`)
  or Wi-Fi (`wlan0`). `deploy.sh` doesn't install it while your session comes
  in another way.
- `deploy/pivpn-box/` is for the PiVPN box at home, not the Pi: the rules that
  limit what the bike may reach there. Install them on the box with

      rsync -a deploy/pivpn-box/ <box>:pivpn-box/ && ssh -t <box> sudo sh pivpn-box/install.sh

## Test
From the repo root, on the laptop or the Pi:

    python3 -m unittest discover -s tests -t .

Tests that need paho-mqtt, PyGObject or gpiozero skip themselves where those
aren't installed.

## Layout
    main.py              entry point: wiring and the GLib main loop
    config.yml           settings; anything left out falls back to pi_tracker/settings.py
    requirements.txt     pip packages for the venv
    map/index.html       the map: where the bike is, in your browser (see Map)
    logs/                pi_tracker.log and its rotated copies (not in git)
    deploy/
      deploy.sh          installs the Pi's system files below
      pi-tracker/        the systemd service
      polkit/            the tracker's rights to the modem's GNSS
      ssh-firewall/      SSH only through the tunnel or Wi-Fi
      wireguard/         the tunnel home: wg0.conf.example, and the timer that keeps it up
      pivpn-box/         for the PiVPN box: what the bike may reach at home
    pi_tracker/
      alarm.py           alarm state, saved to alarm.json on every change
      actions.py         what the commands do: arm and disarm, switch the heater
      commands.py        every command: its name, what it runs, its arguments
      heater.py          the saddle heater: relay and FET on the Sense HAT's P1 and P0, and its thermostat
      button.py          PiJuice SW2: a single press arms; read only while disarmed
      telemetry.py       the telemetry callbacks and the stats they publish
      history.py         telemetry kept as it goes out: saved to a file a day, and in memory while offline
      system_state.py    the tracker's state: alarm, link, bike battery
      sensor_loop.py     reads the thermistors on the ADC; a failed start or read is tried again next round
      workers.py         the GLib timer wrapper, and running the worker threads until SIGINT/SIGTERM
      failure_log.py     logs a job that keeps failing without flooding the log
      systemd.py         tells systemd the app is ready, and feeds its watchdog
      settings.py        settings from config.yml, with a default for each
      log_setup.py       logging to logs/pi_tracker.log, and to the terminal when run by hand
      net/
        mqtt.py          MQTT client, publishing, commands
        modem.py         ModemManager: finds the modem and follows it
      tracking/
        gps.py           the modem's GNSS: kept on, read and published on telemetry/gps
        nmea.py          the NMEA sentences it hands over, as one summary
      sensors/
        base.py          base class for the I2C sensor drivers
        i2c_bus.py       the shared I2C bus
        ina228.py        power monitor on the bike battery (Matek I2C-INA-BM)
        lps22hb.py       pressure and temperature (not read: nothing uses it)
        sgm58031.py      4-channel ADC
        tcs34725.py      colour and light (not read: nothing uses it)
        shtc3.py         humidity and temperature (not working yet)
        thermistor.py    NTC maths: ADC voltage to temperature
    tests/               unit tests, no hardware needed
    docs/                datasheets and the Sense HAT schematic
    examples/            Waveshare demo code, for reference only

New code goes in `pi_tracker/`, with absolute imports
(`from pi_tracker.net import mqtt`) and no `import *`. A new folder only once
there are a few modules for it.

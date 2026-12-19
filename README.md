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
| `arm_alarm` | arms the alarm; a press on the PiJuice's SW1 does too |
| `disarm_alarm` | disarms it; only possible over MQTT |
| `heater_on`, `heater_off` | the saddle heater's thermostat: `heater_on` switches the relay on and holds the hottest thermistor at 45 °C with the MOSFET; `heater_off` switches the MOSFET off, then the relay |
| `heater_relay_on`, `heater_relay_off` | by hand: the saddle heater's relay, on P1 of the Sense HAT (B), on while P1 is high (the relay board's jumpers on H). Off switches the FET off first |
| `heater_fet_on`, `heater_fet_off` | by hand: the saddle heater's MOSFET, on P0, fully on or off |
| `list_history [FROM] [TO]` | lists the saved outages (all, without FROM) on `history/list`; see History |
| `send_history FROM [TO]` | sends the saved readings from FROM to TO on `history/saved`, in parts; see History |

- The new state goes out at once and with every telemetry round, on
  `telemetry/alarm_state` and `telemetry/heater` (`{"relay": 1, "fet": 0, "thermostat": 1, "paused": 0}`).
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
- A heater command published with retain on works once, when it arrives. The
  copy the broker keeps, and hands out again on every reconnect, is ignored.
- A command sent while the tracker is offline still arrives when it reconnects,
  so don't switch the heater on while `pi0w/status` says `offline`.

## History
While the tracker can't reach the broker, each telemetry round only reads the
fields in `history.fields` and keeps them with their time. Once it's back, the
outage is sent, saved, or both (config.yml):

    history:
      fields:
        - power_management.battery_current
        - bike_battery.current_a
      send: true                 # once back online, the outage goes out on history, retained
      save: false                # each outage also goes to a file in <state.directory>/history
      max_readings: 2000         # the automatic send: the newest this many (the file keeps them all)
      part_readings: 2000        # send_history: readings per message, on history/saved
      max_send_readings: 50000   # send_history: a range with more than this is refused

- **Fields:** any field of the telemetry topics, named after its topic: the
  topic without `telemetry/`, slashes as dots, then the field. For example
  `power_management.io_current`, `modem.signal_quality`, `heater.relay`,
  `bike_battery.voltage_v`, `thermistor.AIN0.temperature_c`, and `alarm_state`
  on its own. A field that couldn't be read that round is `null`; the bike
  battery's and the thermistors' readings count for a few seconds.
- **Sent** on `history` at the first round back online, before its telemetry,
  in one message:

      {"start": "2026-12-08T10:02:10+00:00", "end": "2026-12-08T11:01:20+00:00",
       "readings": [{"time": "2026-12-08T10:02:10+00:00", "power_management.battery_current": 420, ...}, ...]}

  `start` and `end` are the outage's. `readings` are its newest
  `history.max_readings`: in a longer outage the first reading comes after
  `start`, and with `save` on its file has the rest. Retained, so a subscriber
  that connects later still gets it, until the next outage replaces it.
- **Saved** as it goes, one file per outage in `<state.directory>/history`,
  a reading per line, straight to the file. While it goes on the file is
  `2026-12-08T10-02-10Z.jsonl.part`, then it's renamed after its first and
  last reading (UTC): `2026-12-08T10-02-10Z_2026-12-08T11-01-20Z.jsonl`.
  After a restart in an outage, its file carries on.
- **Commands**, for the saved outages:
  - `list_history [FROM] [TO]` publishes them on `history/list`: each one's
    file, start, end, and how many of its readings are in the range.
  - `send_history FROM [TO]` sends the saved readings from FROM to TO on
    `history/saved`, not retained, in parts of `history.part_readings`:

        {"part": 1, "parts": 4, "start": "2026-12-08T10:02:10+00:00", "end": "2026-12-08T11:01:20+00:00",
         "readings": [...]}

    `part` and `parts` count across everything the command sends, so you can
    tell whether you got it all. `start` and `end` are those of the outage the
    part comes from, so two outages of 4000 readings come as 4 parts: 2 with
    the first outage's start and end, then 2 with the second's. A range with
    more than `history.max_send_readings` readings is refused on `errors`,
    which says how many it has.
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
| `ssh-firewall/ssh-firewall.nft`, `.service` | `/etc/`, `/etc/systemd/system/` | enabled and loaded |
| `wireguard/wg0.conf` (yours, not in git) | `/etc/wireguard/` | the tunnel home, enabled and started |
| `wireguard/wg-home-check`, `.service`, `.timer` | `/usr/local/sbin/`, `/etc/systemd/system/` | the timer, enabled with the tunnel |

- autosync runs it after every sync (`autosync.sh.example`). That needs sudo
  without a password on the Pi; `sh deploy/deploy.sh` by hand asks sudo itself.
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
    logs/                pi_tracker.log and its rotated copies (not in git)
    deploy/
      deploy.sh          installs the Pi's system files below; autosync runs it
      pi-tracker/        the systemd service
      ssh-firewall/      SSH only through the tunnel or Wi-Fi
      wireguard/         the tunnel home: wg0.conf.example, and the timer that keeps it up
      pivpn-box/         for the PiVPN box: what the bike may reach at home
    pi_tracker/
      alarm.py           alarm state, saved to alarm.json on every change
      actions.py         what the commands do: arm and disarm, switch the heater
      commands.py        every command: its name, what it runs, its arguments
      heater.py          the saddle heater: relay and FET on the Sense HAT's P1 and P0, and its thermostat
      button.py          PiJuice SW1: a single press arms
      telemetry.py       the telemetry callbacks and the stats they publish
      history.py         telemetry kept while offline: sent once back, saved per outage, or both
      latest.py          the latest bike battery and thermistor readings, for the history
      sensor_loop.py     starts and reads the sensors; one that fails is tried again next round
      workers.py         the GLib timer wrapper, and running the worker threads until SIGINT/SIGTERM
      failure_log.py     logs a job that keeps failing without flooding the log
      systemd.py         tells systemd the app is ready, and feeds its watchdog
      settings.py        settings from config.yml, with a default for each
      log_setup.py       logging to logs/pi_tracker.log, and to the terminal when run by hand
      net/
        mqtt.py          MQTT client, publishing, commands
        modem.py         ModemManager: finds the modem and follows it, GPS on/off
      sensors/
        base.py          base class for the I2C sensor drivers
        i2c_bus.py       the shared I2C bus
        ina228.py        power monitor on the bike battery (Matek I2C-INA-BM)
        lps22hb.py       pressure and temperature
        sgm58031.py      4-channel ADC
        tcs34725.py      colour and light
        shtc3.py         humidity and temperature (not working yet)
        thermistor.py    NTC maths: ADC voltage to temperature
    tests/               unit tests, no hardware needed
    docs/                datasheets and the Sense HAT schematic
    examples/            Waveshare demo code, for reference only

New code goes in `pi_tracker/`, with absolute imports
(`from pi_tracker.net import mqtt`) and no `import *`. A new folder only once
there are a few modules for it.

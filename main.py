import sys
import functools
import logging
import os

import smbus2
from pijuice import PiJuice

from pi_tracker import alarm, bike_power, button, heater, history, log_setup, settings, system_state, systemd
from pi_tracker.net.modem import ModemWatcher
from pi_tracker.net.mqtt import mqtt_ini, mqtt_stop, post_message
from pi_tracker.sensor_loop import SensorLoop
from pi_tracker.sensors.i2c_bus import I2CBusManager
from pi_tracker.sensors.ina228 import INA228
from pi_tracker.sensors.sgm58031 import SGM58031
from pi_tracker.telemetry import FIELDS, post_bike_battery, run_thermostat, telemetry
from pi_tracker.tracking import gps
from pi_tracker.workers import StoppableRestartableGiThread, run_with_main_loop

log = logging.getLogger('main')

CONFIG_FILE = 'config.yml'

# The Sense HAT's SHTC3, LPS22HB and TCS34725 aren't read, as nothing uses them;
# their drivers are in pi_tracker/sensors/
SHTC3_I2C_ADDRESS   = 0x70
LPS22HB_I2C_ADDRESS = 0x5C
TCS34725_I2C_ADDRESS = 0x29
SGM_I2C_ADDRESS = 0x48
PI_JUICE_I2C_ADDRESS = 0x14
INA228_I2C_ADDRESS = 0x45    # Matek I2C-INA-BM on the bike battery; 69 in Matek's docs

def sensor_worker(mqtt_client, watchdog, stop_event):
    """The worker thread: the sensor loop, until stop_event is set. Everything else is set up by main()."""
    intervals = settings.current.intervals
    with I2CBusManager(smbus2, 1) as bus:
        # The loop starts the ADC itself, and if it fails to start or to read,
        # tries again next round; see pi_tracker/sensor_loop.py
        sensor_loop = SensorLoop(SGM58031(bus, SGM_I2C_ADDRESS),
                                 publish=functools.partial(post_message, mqtt_client),
                                 publish_every_s=intervals.telemetry_s,
                                 on_round=watchdog.round_done if watchdog else None,
                                 on_thermistors=heater.current.update_readings if heater.current else None,
                                 # Only the heater uses them, and it's paused while either holds
                                 thermistors_paused=lambda: bike_power.is_off() or alarm.armed())
        sensor_loop.run(stop_event, intervals.sensor_loop_s)

def main():
    # Log to logs/pi_tracker.log (and, run by hand, the terminal) at INFO while reading the
    # settings, then switch to the configured level and file rotation; see pi_tracker/log_setup.py.
    # PI_TRACKER_LOG_LEVEL overrides the level in config.yml.
    log_setup.setup(os.environ.get('PI_TRACKER_LOG_LEVEL', 'INFO'))
    settings.current = settings.load(CONFIG_FILE)
    log_cfg = settings.current.log
    log_setup.setup(os.environ.get('PI_TRACKER_LOG_LEVEL') or log_cfg.level, log_cfg.file_max_kb, log_cfg.file_backups)

    # 0 for un-armed, 1 for armed, 3 panic. The state is saved on every change and
    # read back here, so a restart doesn't disarm the tracker.
    state_dir = os.path.expanduser(settings.current.state.directory)
    alarm.current = alarm.AlarmState(os.path.join(state_dir, alarm.FILE_NAME))

    # The saddle heater, switched by MQTT commands: off from here until a command, or a
    # heater_on saved before the restart (below), switches it on, and off again first thing
    # when the app stops. While the alarm is armed (as just loaded) it's paused. Without its
    # pins the tracker runs on, and the heater commands answer with an error.
    try:
        heater_cfg = settings.current.heater
        heater.current = heater.SaddleHeater.open(setpoint_c=heater_cfg.setpoint_c, hysteresis_c=heater_cfg.hysteresis_c,
                                                  cutoff_c=heater_cfg.cutoff_c,
                                                  path=os.path.join(state_dir, heater.FILE_NAME))
        log.info("Saddle heater ready, relay and FET off")
    except Exception:
        log.exception("Can't claim the saddle heater's pins, running without it")

    # Whether the bike battery is on, from the INA228's voltage. While it's off, the heater
    # pauses, the thermistors aren't read, and little goes out; see pi_tracker/bike_power.py
    bike_cfg = settings.current.bike_battery
    bike_power.current = bike_power.BikePower(bike_cfg.off_below_v, bike_cfg.on_from_v, bike_cfg.settle_s,
                                              bike_cfg.post_while_off_s)

    # Telemetry kept with its time as it goes out: saved to a file a day (all the time, or only
    # during an outage), and kept in memory while offline to send once back; see pi_tracker/history.py
    history.current = history.from_settings(settings.current.history, settings.current.outage, state_dir, FIELDS)

    # config.btn_state = {'data': {'SW2': 'NO_EVENT'}, 'error': 'NO_ERROR'}

    intervals = settings.current.intervals

    # The modem is optional: picked up whenever ModemManager reports one, and
    # followed through resets; see pi_tracker/net/modem.py
    modem = ModemWatcher()
    modem.start()

    mqtt_client = mqtt_ini()
    system_state.mqtt_client = mqtt_client  # the state's link; see pi_tracker/system_state.py
    timers = []  # GLib timers: their callbacks run on the main loop, one at a time
    try:
        # Under systemd with WatchdogSec (deploy/pi-tracker@.service): fed from a GLib
        # timer while the sensor loop keeps finishing rounds, so a hang in either one
        # gets the app restarted. Run by hand there's no watchdog.
        watchdog = None
        interval_s = systemd.watchdog_interval_s()
        if interval_s:
            watchdog = systemd.Watchdog(max_round_age_s=interval_s)
            timers.append(StoppableRestartableGiThread(target=watchdog.feed).start(max(1, int(interval_s))))

        # The saddle heater's thermostat: it only switches the FET after heater_on, but its
        # cut-off also watches a heater switched by hand. The sensor loop feeds it the
        # thermistors; see pi_tracker/heater.py
        if heater.current is not None:
            timers.append(StoppableRestartableGiThread(target=run_thermostat, args=(mqtt_client, heater.current)).start(intervals.thermostat_s))

        # The modem's GNSS: on from the start (gps.enabled), and what it sees goes out on telemetry/gps
        # every intervals.gps_s; gps_on and gps_off switch it. See pi_tracker/tracking/gps.py
        gps.current = gps.Gps(functools.partial(post_message, mqtt_client), modem, on=settings.current.gps.enabled)
        gps.current.tick()  # on now, not one interval later
        timers.append(StoppableRestartableGiThread(target=gps.current.tick).start(intervals.gps_s))

        # The workers: blocking loops, each in a thread of its own; the thread takes the
        # function's name. Add more by passing them to run_with_main_loop() too.
        def sensors(stop_event):
            sensor_worker(mqtt_client, watchdog, stop_event)

        # The PiJuice and the INA228's bus are open only around what uses them: their
        # timers, and the main loop that runs them. run_with_main_loop() blocks until
        # the app stops. The INA228 has an SMBus of its own, so the sensor thread's
        # can't switch the address under it.
        with PiJuice(1, PI_JUICE_I2C_ADDRESS) as pijuice, I2CBusManager(smbus2, 1) as bike_battery_bus:
            # thread_post_modem = StoppableRestartableGiThread(target=post_modem, args=(mqtt_client, modem))
            # thread_post_battery = StoppableRestartableGiThread(target=post_battery, args=(mqtt_client, pijuice)).start(60)

            # A single press on SW2 arms the alarm: polled while disarmed. While armed the PiJuice is
            # still read now and then, or it takes the Pi for halted; see pi_tracker/button.py
            button.current = button.Button(pijuice, intervals.button_poll_s)
            timers.append(StoppableRestartableGiThread(target=button.current.check_button).start(intervals.button_poll_s))
            # Offline, telemetry only reads what the history keeps
            timers.append(StoppableRestartableGiThread(target=telemetry, args=(mqtt_client, modem, pijuice)).start(intervals.telemetry_s))
            # The bike battery: a read takes a few ms, so a timer on the main loop, not a worker.
            # It's configured on its first read, which then waits 1 s for its first values (only
            # after the board got power); until it answers, the timer logs and tries again.
            bike_battery = INA228(bike_battery_bus, INA228_I2C_ADDRESS)
            # A heater_on saved before the restart carries on (see pi_tracker/heater.py). One reading
            # first: with the bike battery off it then waits, instead of clicking the relay on for a
            # moment. If the INA228 doesn't answer, it carries on at once, as before patch 0031.
            try:
                post_bike_battery(mqtt_client, bike_battery, bike_power.current)
            except Exception as e:
                log.warning("Can't read the bike battery at start-up: %s", e)
            if heater.current is not None:
                try:
                    heater.current.restore()
                except Exception:
                    log.exception("Can't switch the saddle heater back on")
            timers.append(StoppableRestartableGiThread(target=post_bike_battery, args=(mqtt_client, bike_battery, bike_power.current)).start(intervals.bike_battery_s))

            # Run the GLib main loop, with the workers next to it. Ctrl+C and SIGTERM
            # (systemctl stop) stop them cleanly. If one fails, the others stop too and
            # the exit code is 1, so systemd can restart the tracker; see pi_tracker/workers.py
            systemd.notify('READY=1')  # everything is up; MQTT and the modem connect in the background
            exit_code = run_with_main_loop(sensors)
    finally:
        # The heater first, before anything that could hang: off, and no command switches it on again
        if heater.current is not None:
            log.info("Switching the saddle heater off...")
            try:
                heater.current.close()
            except Exception:
                log.exception("Switching the saddle heater off failed")

        # Also when something failed or got stuck: the timers stop and the status says offline.
        # The loop has stopped by now, so no timer fires on the closed PiJuice or bus in between.
        for timer in timers:
            timer.stop()
        button.current = None  # its PiJuice is closed

        log.info("Stopping mqtt...")
        mqtt_stop(mqtt_client)

    log.info("Exiting the application...")
    sys.exit(exit_code)

    
    # res = modem.command_sync("AT+CFUN?", 10, None)
    # print(res)

    # res = modem.command_sync("AT+CGPS?", 10, None)
    # print(res)

    # trying to disable the modem
    # print(modem.disable_sync(None))
    
    

    # print(modem_state)
    # print(modem_time.get_network_time_sync(None))
    
    # nmea = modem.get_full_sync(None)
    # print(nmea)
    # print(nmea[1].get_cell_id(),
    # 	nmea[1].get_location_area_code(),
    # 	#nmea[1].get_mobile_country_code(),
    # 	#nmea[1].get_mobile_network_code(),
    # 	nmea[1].get_operator_code(),
    # 	nmea[1].get_tracking_area_code())
    
        #print(nmea.get_traces())
    # print(nmea[2].get_traces())

if __name__ == "__main__":
    main()





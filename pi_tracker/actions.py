import logging

from pi_tracker import alarm, button, heater

log = logging.getLogger(__name__)

def arm_alarm():
    # do other things, like play a sound
    if alarm.current.arm():
        log.info("Alarm state is being changed to armed...")
        _follow_alarm()

def disarm_alarm():
    # do other things, like play a sound
    if alarm.armed():
        button.drop_press()  # first, so no poll can arm it again with a press made while armed
    if alarm.current.disarm():
        log.info("Alarm state is being changed to dis-armed...")
        _follow_alarm()

def switch_heater_relay(on):
    """Returns False if there's no heater. Off switches the FET off first."""
    if heater.current is None:
        return False
    heater.current.switch_relay(on)
    _log_heater()
    return True

def switch_heater_fet(on):
    """Returns False if there's no heater."""
    if heater.current is None:
        return False
    heater.current.switch_fet(on)
    _log_heater()
    return True

def switch_heater_thermostat(on):
    """heater_on and heater_off. Returns False if there's no heater."""
    if heater.current is None:
        return False
    if on:
        heater.current.thermostat_on()
    else:
        heater.current.thermostat_off()
    _log_heater()
    return True

def _follow_alarm():
    """The saddle heater pauses while the alarm is armed."""
    if heater.current is None:
        return
    try:
        heater.current.follow_alarm()
    except Exception:
        log.exception("The saddle heater didn't follow the alarm; its thermostat tries again")

def _log_heater():
    state = heater.current.state()
    paused_while = heater.current.paused_while()
    log.info("Saddle heater: relay %s, FET %s, thermostat %s%s",
             *('on' if state[name] else 'off' for name in ('relay', 'fet', 'thermostat')),
             ", paused while " + paused_while if paused_while else "")

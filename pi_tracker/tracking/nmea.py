"""
NMEA 0183 from the modem's GNSS, as ModemManager hands it over: the latest
sentence of each type. summary() turns them into one dict.
"""
import datetime
import functools
import operator

# Talker IDs, as GSV sentences start, and the satellite system each stands for
SYSTEMS = {'GP': 'gps', 'GL': 'glonass', 'GA': 'galileo', 'BD': 'beidou', 'GB': 'beidou', 'GQ': 'qzss',
           'QZ': 'qzss', 'GI': 'navic', 'GN': 'gnss'}

# Of the sentences of one type, the combined one (GN) comes first, then GPS
_PREFERRED = ('GN', 'GP')


def fields(line):
    """The fields of an NMEA sentence, the first being its talker and type; None if it isn't one or its
    checksum is wrong."""
    line = line.strip()
    if not line.startswith('$'):
        return None
    body, _, checksum = line[1:].partition('*')
    try:
        expected = int(checksum[:2], 16)
    except ValueError:  # also no checksum at all
        return None
    if functools.reduce(operator.xor, map(ord, body), 0) != expected:
        return None
    return body.split(',')


def summary(traces):
    """What `traces` say (ModemManager's traces; one can hold several lines), None where they say nothing.
    `fix` is the receiver's own verdict."""
    latest = {}    # type -> {talker: fields}
    in_view = {}   # system -> [[id, elevation, azimuth, signal], ...]
    for trace in traces:
        for line in trace.splitlines():
            parts = fields(line)
            if not parts or len(parts[0]) < 5:
                continue
            name = parts[0]
            if name.startswith('P'):  # proprietary, such as Qualcomm's PQXFI
                latest.setdefault(name, {})[''] = parts
            elif name[2:] == 'GSV':
                in_view.setdefault(SYSTEMS.get(name[:2], name[:2].lower()), []).extend(_satellites(parts))
            else:
                latest.setdefault(name[2:], {})[name[:2]] = parts

    gga = _pick(latest.get('GGA'))
    rmc = _pick(latest.get('RMC'))
    pqxfi = _pick(latest.get('PQXFI'))
    gsas = _ordered(latest.get('GSA'))  # one per system; the DOPs are the combined fix's
    fix_types = [kind for kind in (_int(_at(gsa, 2)) for gsa in gsas) if kind is not None]
    dops = next((gsa for gsa in gsas if _float(_at(gsa, 15)) is not None), None)

    latitude = _degrees(_at(gga, 2), _at(gga, 3))
    longitude = _degrees(_at(gga, 4), _at(gga, 5))
    if latitude is None or longitude is None:
        latitude, longitude = _degrees(_at(rmc, 3), _at(rmc, 4)), _degrees(_at(rmc, 5), _at(rmc, 6))
    if rmc:
        fix = _at(rmc, 2) == 'A'
    else:
        fix = (_int(_at(gga, 6)) or 0) > 0
    knots = _float(_at(rmc, 7))
    return {
        'fix': fix,
        'time': _time(_at(rmc, 1), _at(rmc, 9)),
        'latitude': latitude,
        'longitude': longitude,
        'altitude_m': _float(_at(gga, 9)),
        'speed_kmh': None if knots is None else round(knots * 1.852, 1),
        'course_deg': _float(_at(rmc, 8)),
        'fix_type': max(fix_types, default=None),  # 1 none, 2 2D, 3 3D
        'satellites_used': _int(_at(gga, 7)),
        'hdop': _float(_at(gga, 8)) if gga else _float(_at(dops, 16)),
        'pdop': _float(_at(dops, 15)),
        'vdop': _float(_at(dops, 17)),
        'error_h_m': _float(_at(pqxfi, 7)),  # Qualcomm's own estimate of the position's error
        'error_v_m': _float(_at(pqxfi, 8)),
        'in_view': in_view,
    }


def _ordered(by_talker):
    """The sentences of one type, in _PREFERRED order, then the others."""
    rank = lambda item: _PREFERRED.index(item[0]) if item[0] in _PREFERRED else len(_PREFERRED)
    return [parts for _, parts in sorted((by_talker or {}).items(), key=rank)]


def _pick(by_talker):
    """The sentence to use of those of one type."""
    return next(iter(_ordered(by_talker)), None)


def _satellites(parts):
    """[id, elevation, azimuth, signal] of each satellite in a GSV sentence. A trailing field or two (the
    signal ID) are left out."""
    rest = parts[4:]
    return [[_int(rest[i]), _int(rest[i + 1]), _int(rest[i + 2]), _int(rest[i + 3])]
            for i in range(0, len(rest) - 3, 4) if rest[i]]


def _at(parts, index):
    return parts[index] if parts and index < len(parts) else ''


def _float(text):
    try:
        return float(text)
    except ValueError:
        return None


def _int(text):
    number = _float(text)
    return None if number is None else int(number)


def _degrees(text, hemisphere):
    """Decimal degrees from NMEA's (d)ddmm.mmmm, negative south and west."""
    number = _float(text)
    if number is None or hemisphere not in ('N', 'S', 'E', 'W'):
        return None
    whole = int(number // 100)
    degrees = whole + (number - whole * 100) / 60
    return round(-degrees if hemisphere in ('S', 'W') else degrees, 6)


def _time(clock, date):
    """ISO 8601 in UTC from RMC's hhmmss.ss and ddmmyy."""
    try:
        moment = datetime.datetime.strptime(date + clock.split('.')[0], '%d%m%y%H%M%S')
    except ValueError:
        return None
    return moment.strftime('%Y-%m-%dT%H:%M:%SZ')

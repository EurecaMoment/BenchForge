"""Photographic camera exposure shared by scene compilation and saved captures."""
import math

EXPOSURE_ATTRIBUTES = {
    'compensation_ev': 'exposure',
    'f_stop': 'exposure:fStop',
    'time_seconds': 'exposure:time',
    'iso': 'exposure:iso',
    'responsivity': 'exposure:responsivity',
}


def validate_exposure(value):
    if not isinstance(value, dict) or value.keys() - EXPOSURE_ATTRIBUTES.keys():
        raise ValueError('camera exposure accepts compensation_ev, f_stop, time_seconds, iso and responsivity')
    for key, number in value.items():
        if type(number) not in (int, float) or not math.isfinite(number):
            raise ValueError('camera exposure.' + key + ' must be finite')
        if key != 'compensation_ev' and (number < 0 or key == 'f_stop' and number == 0):
            raise ValueError('camera exposure.' + key + ' must be nonnegative, with a positive f_stop')
    return value


def uses_scene_meter(camera, environment):
    """An EV offset alone adjusts the scene's metered gain on Tianshu."""
    return 'exposure' not in environment and not (camera.get('exposure', {}).keys() - {'compensation_ev'})


def exposure_attributes(camera, environment):
    """Apply EV-only compensation to the selected preset; preserve absolute camera controls."""
    controls = validate_exposure(camera['exposure']) if 'exposure' in camera else {}
    if 'exposure' in environment and not (controls.keys() - {'compensation_ev'}):
        value = {'compensation_ev': 0, 'f_stop': 5, 'time_seconds': .02,
                 'responsivity': 1.1026709, 'iso': 100 * 2 ** environment['exposure'],
                 **controls}
    else:
        value = controls
    return {EXPOSURE_ATTRIBUTES[key]: number for key, number in value.items()}


def linear_exposure_scale(camera, environment):
    """Compute the OpenUSD photographic gain from the same attributes used by the compiler."""
    attrs = exposure_attributes(camera, environment)
    time = attrs.get('exposure:time', 1)
    iso = attrs.get('exposure:iso', 100)
    responsivity = attrs.get('exposure:responsivity', 1)
    if 0 in (time, iso, responsivity):
        return 0.0
    stops = (attrs.get('exposure', 0) + math.log2(time) + (math.log2(iso) - math.log2(100))
             + math.log2(responsivity) - 2 * math.log2(attrs.get('exposure:fStop', 1)))
    try:
        return 2.0 ** stops
    except OverflowError:
        return math.inf


def saved_camera_exposure(camera):
    """Copy the evaluated source camera controls, including USD fallback values."""
    prim = camera.GetPrim()
    if not any(prim.GetAttribute(name).HasAuthoredValueOpinion() for name in EXPOSURE_ATTRIBUTES.values()):
        return None
    return validate_exposure({key: float(prim.GetAttribute(name).Get())
                              for key, name in EXPOSURE_ATTRIBUTES.items()})

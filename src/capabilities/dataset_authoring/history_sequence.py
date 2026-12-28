"""Read a single persistent object timeline."""
from itertools import groupby

def container_history(p):
    frames = sorted(p['history'], key=lambda frame: frame['time'])
    return {'sequence': [location for location, _ in groupby(
        frame[p['object']] for frame in frames) if location is not None]}

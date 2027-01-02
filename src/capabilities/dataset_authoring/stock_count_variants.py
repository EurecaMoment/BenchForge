"""Exact travel counts for the complete-step arrival contract."""
from fractions import Fraction
import math


def _distance(value):
    if type(value) is int and value >= 0:
        return Fraction(value)
    if type(value) is float and math.isfinite(value) and value >= 0:
        # Use the decimal quantity seen by the solver, including at divisibility boundaries.
        return Fraction(str(value))
    raise ValueError('Distances must be finite nonnegative numbers')


def exact_steps(parameters):
    length = _distance(parameters['length'])
    step = _distance(parameters['step'])
    if not step:
        raise ValueError('The fixed step size must be positive')
    count, remainder = divmod(length, step)
    return {'value': 'impossible' if remainder else count}


def exact_step_trials(parameters):
    length, step = parameters['length'], parameters['step']
    if not length:
        yield 'length', step
        yield 'step', 2 if step == 1 else 1
        return
    # An integral positive count fixes either quantity when the other is frozen.
    # Use a separate matched peer for an answer-preserving trial in that case.
    yield 'length', 0
    yield 'step', length
    yield 'step', math.floor(length) + 1
    yield 'step', math.floor(length) + 2

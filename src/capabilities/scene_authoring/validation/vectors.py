"""Shared finite-vector checks for the service and isolated scene tools."""
import math


# Throw a clear contract validation error when the condition is not met.
def require(ok, message):
    if not ok: raise ValueError(message)


# Validate fixed-length numeric lists, requiring finite values within a specified closed interval.
def numbers(value, length, lo, hi, context='vector'):
    label = 'invalid vector' if context == 'vector' else context
    require(isinstance(value, list) and len(value) == length, f'{label}: expected {length} numbers; got {value!r}')
    require(all(type(v) in (float, int) and math.isfinite(v) and lo <= v <= hi for v in value),
            f'{label}: expected finite numbers in [{lo}, {hi}]; got {value!r}')

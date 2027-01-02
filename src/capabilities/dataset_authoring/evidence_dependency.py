"""A certified measurement cannot resolve a specific observation dependency."""


class ParameterError(ValueError):
    """A deterministic contract violation with a machine-addressable correction."""

    def __init__(self, field, expected, *, actual=..., candidates=None):
        self.field = 'parameters.' + field if field else 'parameters'
        self.expected = expected
        self.actual_type = type(actual).__name__ if actual is not ... else None
        self.candidates = candidates
        detail = f' Received {self.actual_type}.' if self.actual_type else ''
        super().__init__(f'{self.field}: {expected}{detail}')


class EvidenceDependencyError(ValueError):
    def __init__(self, message, kind, **parameters):
        super().__init__(message)
        self.dependency = {'kind': kind, **parameters}


class PublicInputGap(ValueError):
    """An S4 presentation can add these roles without revoking its S3 source."""
    field = 'question_spec.observation_inputs'

    def __init__(self, missing, message='Assessment input contract is missing required target evidence'):
        self.missing_roles = sorted(set(missing))
        super().__init__(message + ': ' + ', '.join(self.missing_roles) + '. '
                         'Attach the required public file and set its role in question_spec.observation_inputs. '
                         'Use the zero-based index within media or assets. Put new overlays in question_assets '
                         'after existing assets. Reuse the accepted frame and leave the original media intact.')


def evidence_finding(error):
    from capabilities.dataset_authoring.evidence_contract import (
        MissingNativeDerivation, MissingObservation, NativeInputError, ReplayMismatch,
    )

    if isinstance(error, PublicInputGap):
        return {'field': error.field, 'missing_roles': error.missing_roles, 'owner_stage': 'S4',
                'recovery': 'bind_public_inputs', 'next': str(error)}
    if isinstance(error, EvidenceDependencyError):
        return {'dependency': error.dependency}
    if isinstance(error, MissingObservation):
        return {'dependency': {'kind': 'observation_source'}, 'next': str(error)}
    if isinstance(error, (MissingNativeDerivation, NativeInputError, ReplayMismatch)):
        field = 'answer_selector' if isinstance(error, ReplayMismatch) else 'provenance.derivation'
        return {'field': field, 'next': str(error), 'local_revision': True}
    if isinstance(error, ParameterError):
        return {'field': error.field, 'expected': error.expected, 'next': str(error),
                'local_revision': True,
                **({'actual_type': error.actual_type} if error.actual_type else {}),
                **({'candidates': error.candidates} if error.candidates is not None else {})}
    if isinstance(error, ValueError) and isinstance(getattr(error, 'field', None), str):
        return {'field': error.field, 'next': str(error)}
    return {}

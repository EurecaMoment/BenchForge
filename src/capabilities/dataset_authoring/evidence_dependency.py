"""A certified measurement cannot resolve a specific observation dependency."""


class ParameterError(ValueError):
    """A deterministic contract violation with a machine-addressable correction."""

    def __init__(self, field, expected):
        self.field = 'parameters.' + field
        self.expected = expected
        super().__init__(f'{self.field}: {expected}')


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
    if isinstance(error, PublicInputGap):
        return {'field': error.field, 'missing_roles': error.missing_roles, 'owner_stage': 'S4',
                'recovery': 'bind_public_inputs', 'next': str(error)}
    if isinstance(error, EvidenceDependencyError):
        return {'dependency': error.dependency}
    if isinstance(error, ValueError) and isinstance(getattr(error, 'field', None), str):
        return {'field': error.field, 'next': str(error)}
    return {}

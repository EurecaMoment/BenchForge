"""A certified measurement cannot resolve a specific observation dependency."""


class EvidenceDependencyError(ValueError):
    def __init__(self, message, kind, **parameters):
        super().__init__(message)
        self.dependency = {'kind': kind, **parameters}


def evidence_finding(error):
    if isinstance(error, EvidenceDependencyError):
        return {'dependency': error.dependency}
    if isinstance(error, ValueError) and isinstance(getattr(error, 'field', None), str):
        return {'field': error.field, 'next': str(error)}
    return {}
